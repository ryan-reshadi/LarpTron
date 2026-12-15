"""Provider-neutral local model interface and the Magnitude HTTP adapter.

OpenUltron sends local interpretation prompts through this interface. The
configured route is Magnitude's loopback OpenAI-compatible inference API; no
other local server or cloud provider is used as a fallback.
"""

from __future__ import annotations

import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse

import httpx

from ultron.orchestrator.config import (
    DEFAULT_MAGNITUDE_BASE_URL,
    ConfigError,
    OrchestratorConfig,
)
from ultron.orchestrator.models import OrchestratorError


class LocalModelError(OrchestratorError):
    """A normalized local-model failure with a stable outcome code."""

    code = "local_model_error"
    retryable = False

    def __init__(self, message: str, *, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class LocalProviderUnavailable(LocalModelError):
    code = "provider_unavailable"
    retryable = True


class LocalModelUnavailable(LocalModelError):
    code = "model_unavailable"
    retryable = False


class LocalModelTimeout(LocalModelError):
    code = "timeout"
    retryable = True


class LocalInvalidResponse(LocalModelError):
    code = "invalid_response"
    retryable = False


class LocalGenerationFailure(LocalModelError):
    code = "generation_failure"
    retryable = True


class LocalModelCancelled(LocalModelError):
    code = "cancelled"
    retryable = False


class CancelToken:
    """A small cooperative cancellation flag for one provider call."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def raise_if_cancelled(self) -> None:
        if self.cancelled:
            raise LocalModelCancelled("the local model call was cancelled")


@dataclass
class LocalCompletion:
    text: str
    provider: str
    model: str
    usage: dict[str, Any] = field(default_factory=dict)
    elapsed: float = 0.0
    time_to_first_token: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "provider": self.provider,
            "model": self.model,
            "usage": dict(self.usage),
            "elapsed": self.elapsed,
            "time_to_first_token": self.time_to_first_token,
        }


class LocalModelProvider(ABC):
    """What one local interpretation model needs to expose."""

    name: str = ""
    model: str = ""
    base_url: str = ""

    @abstractmethod
    def list_models(self, *, timeout: float | None = None) -> list[dict[str, Any]]:
        """Return the model inventory as OpenAI-style model objects."""

    @abstractmethod
    def complete(
        self,
        messages: Sequence[Mapping[str, str]],
        *,
        temperature: float = 0.0,
        max_tokens: int = 600,
        timeout: float = 30.0,
        reasoning_effort: str = "",
        cancel_token: CancelToken | None = None,
    ) -> LocalCompletion:
        """Run one non-streaming completion that returns one compact JSON object."""

    def health(self, *, timeout: float | None = None) -> dict[str, Any]:
        """Report availability. Never raises."""
        started = time.monotonic()
        try:
            models = self.list_models(timeout=timeout)
            ids = [str(item.get("id") or "") for item in models]
            return {
                "available": True,
                "provider": self.name,
                "base_url": self.base_url,
                "model": self.model,
                "model_available": self.model in ids,
                "models": ids,
                "elapsed": time.monotonic() - started,
            }
        except LocalModelError as exc:
            return {
                "available": False,
                "provider": self.name,
                "base_url": self.base_url,
                "model": self.model,
                "model_available": False,
                "reason": str(exc),
                "error_code": exc.code,
                "elapsed": time.monotonic() - started,
            }

    def close(self) -> None:
        """Release client resources. Idempotent."""


def _is_loopback_base_url(base_url: str) -> bool:
    parsed = urlparse(base_url)
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").strip().lower()
    return host in {"127.0.0.1", "localhost", "::1"}


class MagnitudeProvider(LocalModelProvider):
    """Magnitude's OpenAI-compatible loopback inference API.

    The exact model id from ``GET /models`` is validated before a completion is
    sent. The configured base URL must be loopback: network access is never
    turned on implicitly.
    """

    name = "magnitude"

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_MAGNITUDE_BASE_URL,
        model: str,
        temperature: float = 0.0,
        max_tokens: int = 600,
        timeout: float = 30.0,
        reasoning_effort: str = "",
        model_check_ttl: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        if not _is_loopback_base_url(self.base_url):
            raise ConfigError(
                "Magnitude base URL must be a loopback http(s) address such as "
                f"{DEFAULT_MAGNITUDE_BASE_URL}, not {base_url!r}"
            )
        self.model = str(model or "").strip()
        if not self.model:
            raise ConfigError(
                "a Magnitude model id is required; set ULTRON_LOCAL_MODEL_ID "
                f"to an exact id from GET {self.base_url}/models"
            )
        self.temperature = float(temperature)
        self.max_tokens = int(max_tokens)
        self.timeout = float(timeout)
        self.reasoning_effort = str(reasoning_effort or "").strip()
        self.model_check_ttl = max(0.0, float(model_check_ttl))
        self._transport = transport
        self._client: httpx.Client | None = None
        self._lock = threading.Lock()
        self._models_cache: list[dict[str, Any]] = []
        self._models_checked_at = 0.0

    def _http(self, timeout: float) -> httpx.Client:
        with self._lock:
            if self._client is None:
                self._client = httpx.Client(
                    timeout=httpx.Timeout(float(timeout)),
                    transport=self._transport,
                    headers={"Accept": "application/json"},
                )
            return self._client

    def _error_code(self, exc: httpx.HTTPError) -> LocalModelError:
        if isinstance(exc, httpx.TimeoutException):
            return LocalModelTimeout(
                f"Magnitude at {self.base_url} did not answer within "
                f"{self.timeout:.0f} s"
            )
        return LocalProviderUnavailable(
            f"Magnitude is not reachable at {self.base_url}: {exc}"
        )

    def list_models(self, *, timeout: float | None = None) -> list[dict[str, Any]]:
        effective = float(timeout if timeout is not None else self.timeout)
        url = f"{self.base_url}/models"
        try:
            response = self._http(effective).get(url, timeout=effective)
        except httpx.HTTPError as exc:
            raise self._error_code(exc) from exc
        if response.status_code >= 400:
            raise LocalProviderUnavailable(
                f"Magnitude model list returned HTTP {response.status_code}: "
                f"{response.text[:400]}",
                status=response.status_code,
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise LocalInvalidResponse(
                "Magnitude model list returned non-JSON content"
            ) from exc
        data = payload.get("data") if isinstance(payload, Mapping) else None
        if not isinstance(data, list):
            raise LocalInvalidResponse(
                "Magnitude model list did not contain a data array"
            )
        models: list[dict[str, Any]] = []
        for item in data:
            if isinstance(item, Mapping) and item.get("id"):
                models.append(dict(item))
        with self._lock:
            self._models_cache = models
            self._models_checked_at = time.monotonic()
        return models

    def verify_model(self, *, force: bool = False, timeout: float | None = None) -> str:
        """Confirm the configured model id is in Magnitude's current inventory."""
        with self._lock:
            fresh = (
                not force
                and self._models_cache
                and time.monotonic() - self._models_checked_at <= self.model_check_ttl
            )
            cached = list(self._models_cache) if fresh else []
        models = cached or self.list_models(timeout=timeout)
        ids = [str(item.get("id") or "") for item in models]
        if self.model not in ids:
            available = ", ".join(ids) if ids else "none"
            raise LocalModelUnavailable(
                f"the configured model {self.model!r} is not available from "
                f"Magnitude at {self.base_url}; available ids: {available}. "
                f"Set ULTRON_LOCAL_MODEL_ID to one exact id from "
                f"GET {self.base_url}/models",
            )
        return self.model

    def complete(
        self,
        messages: Sequence[Mapping[str, str]],
        *,
        temperature: float = 0.0,
        max_tokens: int = 600,
        timeout: float = 30.0,
        reasoning_effort: str = "",
        cancel_token: CancelToken | None = None,
    ) -> LocalCompletion:
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()
        self.verify_model(timeout=min(float(timeout), 5.0))
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {
                    "role": str(item.get("role") or "user"),
                    "content": str(item.get("content") or ""),
                }
                for item in messages
            ],
            "temperature": float(
                temperature if temperature is not None else self.temperature
            ),
            "max_tokens": int(
                max_tokens if max_tokens is not None else self.max_tokens
            ),
            "stream": False,
        }
        effort = str(
            reasoning_effort if reasoning_effort is not None else self.reasoning_effort
        ).strip()
        if effort:
            payload["reasoning_effort"] = effort
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()
        url = f"{self.base_url}/chat/completions"
        started = time.monotonic()
        try:
            response = self._http(float(timeout)).post(
                url, json=payload, timeout=float(timeout)
            )
        except httpx.HTTPError as exc:
            raise self._error_code(exc) from exc
        elapsed = time.monotonic() - started
        if response.status_code >= 400:
            body = response.text[:500]
            if response.status_code == 404 or "model" in body.lower():
                if "not found" in body.lower() or "unknown model" in body.lower():
                    raise LocalModelUnavailable(
                        f"Magnitude refused model {self.model!r} "
                        f"(HTTP {response.status_code}): {body}",
                        status=response.status_code,
                    )
            raise LocalGenerationFailure(
                f"Magnitude generation failed with HTTP "
                f"{response.status_code}: {body}",
                status=response.status_code,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise LocalInvalidResponse(
                "Magnitude returned a non-JSON completion response"
            ) from exc
        if not isinstance(data, Mapping):
            raise LocalInvalidResponse(
                "Magnitude returned an unexpected completion shape"
            )
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LocalInvalidResponse(
                "Magnitude returned no completion choices"
            )
        first = choices[0] if isinstance(choices[0], Mapping) else {}
        raw_message = first.get("message")
        message = raw_message if isinstance(raw_message, Mapping) else {}
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            reason = str(first.get("finish_reason") or "")
            if reason and reason != "stop":
                raise LocalGenerationFailure(
                    f"Magnitude finished without usable content ({reason})"
                )
            raise LocalInvalidResponse("Magnitude returned an empty reply")
        raw_timings = data.get("timings")
        timings = raw_timings if isinstance(raw_timings, Mapping) else {}
        ttft = timings.get("time_to_first_token_ms")
        try:
            ttft_seconds = float(ttft) / 1000.0 if ttft is not None else None
        except (TypeError, ValueError):
            ttft_seconds = None
        usage = data.get("usage") if isinstance(data.get("usage"), Mapping) else {}
        return LocalCompletion(
            text=content,
            provider=self.name,
            model=str(data.get("model") or self.model),
            usage=dict(usage),
            elapsed=elapsed,
            time_to_first_token=ttft_seconds,
            raw=dict(data),
        )

    def close(self) -> None:
        with self._lock:
            client, self._client = self._client, None
        if client is not None:
            client.close()


def build_local_provider(
    config: OrchestratorConfig,
) -> LocalModelProvider | None:
    """Build the configured local model provider. ``none`` disables the layer."""
    provider = str(getattr(config, "local_provider", "none") or "none").strip().lower()
    if provider in {"", "none", "off", "disabled"}:
        return None
    if provider == "magnitude":
        return MagnitudeProvider(
            base_url=config.magnitude_base_url,
            model=config.local_model,
            temperature=config.local_temperature,
            max_tokens=config.local_max_tokens,
            timeout=config.local_timeout,
            reasoning_effort=config.local_reasoning_effort,
            model_check_ttl=config.local_model_check_ttl,
        )
    raise ConfigError(
        "ULTRON_LOCAL_PROVIDER must be one of none or magnitude, "
        f"not {provider!r}"
    )


__all__ = [
    "CancelToken",
    "LocalCompletion",
    "LocalGenerationFailure",
    "LocalInvalidResponse",
    "LocalModelCancelled",
    "LocalModelError",
    "LocalModelProvider",
    "LocalModelTimeout",
    "LocalModelUnavailable",
    "LocalProviderUnavailable",
    "MagnitudeProvider",
    "build_local_provider",
]
