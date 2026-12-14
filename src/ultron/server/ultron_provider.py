"""Local-first model routing for the Ultron assistant brain.

``ULTRON_PROVIDER`` selects where a chat goes:

``local`` (default)
    Ollama on this PC only (``http://127.0.0.1:11434``). No cloud connection
    is opened, not even a health probe.
``cloud``
    OmniRoute on this machine only. If the gateway is down or unconfigured the
    answer is a clear error; no local answer is substituted. Must be asked for
    explicitly.
``auto``
    OmniRoute only while its health probe answers, otherwise local. Still an
    explicit opt-in, never the default.

The local path speaks Ollama's native ``/api/chat`` so the assistant keeps
tool calling, streaming, multi-turn history and tool results. ``num_ctx`` is
set per request (Ollama's default 4k is too small for a tool-heavy prompt and
silently cuts the conversation).
"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Iterator

import httpx

DEFAULT_LOCAL_URL = "http://127.0.0.1:11434"
DEFAULT_LOCAL_MODEL = "qwen2.5-coder:7b"
DEFAULT_CLOUD_URL = "http://127.0.0.1:20128"

_HEALTH: dict[str, Any] = {"at": 0.0, "ok": False}


class BrainLocalError(RuntimeError):
    """The local model could not answer, with a message meant for the user."""


def provider() -> str:
    """Return ``local``, ``cloud`` or ``auto``. Unknown values mean ``local``."""
    raw = os.environ.get("ULTRON_PROVIDER", "local").strip().lower()
    if raw in {"cloud", "omniroute", "remote"}:
        return "cloud"
    if raw in {"auto", "hybrid", "local-first"}:
        return "auto"
    return "local"


def cloud_url() -> str:
    return (
        os.environ.get("OMNIROUTE_URL")
        or os.environ.get("ULTRON_CLOUD_URL")
        or DEFAULT_CLOUD_URL
    ).rstrip("/")


def cloud_model() -> str:
    return os.environ.get("ULTRON_CLOUD_MODEL", "ultron-free").strip()


def cloud_reachable() -> bool:
    """Cached (30 s) health probe of the cloud gateway. Never called in local mode."""
    if time.time() - _HEALTH["at"] < 30:
        return bool(_HEALTH["ok"])
    try:
        ok = httpx.get(f"{cloud_url()}/", timeout=2.0).status_code < 500
    except Exception:
        ok = False
    _HEALTH.update(at=time.time(), ok=ok)
    return ok


def local_url() -> str:
    return (os.environ.get("OLLAMA_HOST") or DEFAULT_LOCAL_URL).rstrip("/")


def local_model() -> str:
    model = (
        os.environ.get("ULTRON_LOCAL_MODEL")
        or os.environ.get("OMNIROUTE_LOCAL_FALLBACK")
        or DEFAULT_LOCAL_MODEL
    )
    return model.strip() or DEFAULT_LOCAL_MODEL


def _num_ctx() -> int:
    try:
        return max(2048, int(os.environ.get("ULTRON_NUM_CTX", "8192")))
    except ValueError:
        return 8192


def _max_tokens() -> int:
    try:
        return max(64, int(os.environ.get("ULTRON_MAX_TOKENS", "700")))
    except ValueError:
        return 700


def _temperature() -> float:
    try:
        return float(os.environ.get("ULTRON_TEMPERATURE", "0.3"))
    except ValueError:
        return 0.3


def _keep_alive() -> str:
    return os.environ.get("ULTRON_KEEP_ALIVE", "30m")


def cloud_offline_text() -> str:
    """Clear refusal for cloud mode with no gateway. No fallback, no local answer."""
    return (
        f"Cloud mode is on (ULTRON_PROVIDER=cloud), but no gateway answered at "
        f"{cloud_url()}. No chat was sent and no local answer was substituted. "
        "Install OmniRoute and add a provider key, or start Ultron with "
        "ULTRON_PROVIDER=local."
    )


def cloud_error_text(exc: Exception) -> str:
    """Clear refusal when the gateway itself fails in cloud mode."""
    return (
        f"Cloud mode is on (ULTRON_PROVIDER=cloud) and the gateway at {cloud_url()} "
        f"answered with an error ({type(exc).__name__}). No local answer was "
        "substituted. Check the gateway's provider keys and model combo, or start "
        "Ultron with ULTRON_PROVIDER=local."
    )


def _offline_text() -> str:
    return (
        f"I can't reach Ollama at {local_url()}. Start Ollama, then try again. "
        "If Ollama runs on another port, set OLLAMA_HOST."
    )


def _missing_model_text(model: str) -> str:
    return (
        f"The local model '{model}' is not installed in Ollama. Run "
        f"'ollama pull {model}' in a terminal, then try again."
    )


def _timeout_text() -> str:
    return (
        "The local model took too long to answer. It may still be loading; "
        "try once more, or use a smaller model with ULTRON_LOCAL_MODEL."
    )


def _arguments(raw: Any) -> str:
    if isinstance(raw, dict):
        return json.dumps(raw, ensure_ascii=False)
    return str(raw or "{}")


def to_ollama_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert OpenAI-style history to Ollama's native message shape.

    Ollama wants tool-call ``arguments`` as an object, not a JSON string, and
    keeps the assistant tool-call message in history before the tool results.
    Tool messages carry ``tool_name`` when it is known.
    """
    out: list[dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        if role not in {"system", "user", "assistant", "tool"}:
            continue
        item: dict[str, Any] = {"role": role, "content": message.get("content") or ""}
        calls = message.get("tool_calls") or []
        if role == "assistant" and calls:
            converted = []
            for call in calls:
                fn = call.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except (json.JSONDecodeError, TypeError):
                    args = {}
                converted.append(
                    {"function": {"name": fn.get("name", ""), "arguments": args}}
                )
            item["tool_calls"] = converted
        if role == "tool" and message.get("tool_name"):
            item["tool_name"] = message["tool_name"]
        out.append(item)
    return out


def _payload(
    messages: list[dict[str, Any]], tools: list[dict] | None, *, stream: bool
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": local_model(),
        "messages": to_ollama_messages(messages),
        "stream": stream,
        # Qwen3.5 and friends spend the whole budget "thinking" otherwise.
        "think": False,
        "keep_alive": _keep_alive(),
        "options": {
            "num_ctx": _num_ctx(),
            "num_predict": _max_tokens(),
            "temperature": _temperature(),
        },
    }
    if tools:
        payload["tools"] = tools
    return payload


def _tool_calls(raw_calls: list[dict], start: int = 0) -> list[dict[str, Any]]:
    out = []
    for i, call in enumerate(raw_calls, start=start):
        fn = call.get("function") or {}
        out.append(
            {
                "id": call.get("id") or f"call_{i}",
                "type": "function",
                "function": {
                    "name": fn.get("name", ""),
                    "arguments": _arguments(fn.get("arguments")),
                },
            }
        )
    return out


def local_chat(messages: list[dict[str, Any]], tools: list[dict] | None = None) -> dict:
    """One non-streamed answer from the local model. Raises BrainLocalError."""
    payload = _payload(messages, tools, stream=False)
    model = payload["model"]
    try:
        response = httpx.post(
            f"{local_url()}/api/chat",
            json=payload,
            timeout=httpx.Timeout(300.0, connect=10.0),
        )
    except httpx.ConnectError as exc:
        raise BrainLocalError(_offline_text()) from exc
    except httpx.TimeoutException as exc:
        raise BrainLocalError(_timeout_text()) from exc
    if response.status_code == 404:
        raise BrainLocalError(_missing_model_text(model))
    response.raise_for_status()
    data = response.json()
    message = data.get("message") or {}
    return {
        "role": "assistant",
        "content": message.get("content") or "",
        "tool_calls": _tool_calls(message.get("tool_calls") or []) or None,
    }


def local_chat_stream(
    messages: list[dict[str, Any]], tools: list[dict] | None = None
) -> Iterator[str]:
    """Stream text deltas from the local model.

    Returns (via ``StopIteration.value``) the full assistant message, in the
    same shape as the cloud path: ``{"content": ..., "tool_calls": ...}``.
    Errors are yielded as a friendly sentence so the user sees the reason
    instead of a generic failure.
    """
    payload = _payload(messages, tools, stream=True)
    model = payload["model"]
    content = ""
    calls: list[dict[str, Any]] = []
    try:
        with httpx.stream(
            "POST",
            f"{local_url()}/api/chat",
            json=payload,
            timeout=httpx.Timeout(300.0, connect=10.0),
        ) as response:
            if response.status_code == 404:
                yield _missing_model_text(model)
                return {"role": "assistant", "content": "", "tool_calls": None}
            response.raise_for_status()
            for line in response.iter_lines():
                if not line.strip():
                    continue
                try:
                    chunk = json.loads(line)
                except json.JSONDecodeError:
                    continue
                message = chunk.get("message") or {}
                delta = message.get("content") or ""
                if delta:
                    content += delta
                    yield delta
                calls.extend(
                    _tool_calls(message.get("tool_calls") or [], start=len(calls))
                )
                if chunk.get("done", False):
                    break
    except httpx.ConnectError:
        yield _offline_text()
        return {"role": "assistant", "content": "", "tool_calls": None}
    except httpx.TimeoutException:
        yield _timeout_text()
        return {"role": "assistant", "content": "", "tool_calls": None}
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": calls or None,
    }


__all__ = [
    "BrainLocalError",
    "cloud_error_text",
    "cloud_model",
    "cloud_offline_text",
    "cloud_reachable",
    "cloud_url",
    "local_chat",
    "local_chat_stream",
    "local_model",
    "local_url",
    "provider",
    "to_ollama_messages",
]
