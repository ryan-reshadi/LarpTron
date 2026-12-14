"""Agent runtime boundary and the OpenCode adapter.

OpenUltron owns sessions, policy and state. A runtime only executes a role
prompt and returns text, tool events and an external session id. The OpenCode
adapter talks to the documented HTTP API of ``opencode serve`` (``/session``,
``/session/:id/message``, ``/session/:id/abort``); it never drives a terminal
with keystrokes.

The adapter is verified against the OpenAPI document the server publishes at
``/doc``. No method is invented: if the server answers an unknown route, the
adapter reports the status and body instead of guessing.
"""

from __future__ import annotations

import base64
import logging
import os
import shutil
import socket
import subprocess
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

import httpx

from ultron.orchestrator.models import OrchestratorError

logger = logging.getLogger(__name__)

EventSink = Callable[["RuntimeEvent"], None]


class RuntimeError_(OrchestratorError):
    """The runtime cannot be used right now."""


class RuntimeUnavailable(RuntimeError_):
    """The runtime is not installed, not reachable or not healthy."""


class Cancelled(RuntimeError_):
    """The caller cancelled the run."""


class CancellationToken:
    """A cooperative cancel flag shared by the scheduler and a runtime call."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def raise_if_cancelled(self) -> None:
        if self.cancelled:
            raise Cancelled("the mission was cancelled")

    def wait(self, seconds: float) -> bool:
        """Sleep in small steps. Returns False when cancelled meanwhile."""
        end = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < end:
            if self.cancelled:
                return False
            time.sleep(min(0.05, max(0.0, end - time.monotonic())))
        return not self.cancelled


@dataclass
class RuntimeRequest:
    role: str
    prompt: str
    system_prompt: str = ""
    mission_id: str = ""
    conversation_id: str = ""
    provider: str = ""
    model: str = ""
    workspace: str = ""
    session_id: str = ""
    timeout: float = 900.0
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass
class RuntimeEvent:
    kind: str
    text: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "text": self.text,
            "data": dict(self.data),
            "timestamp": self.timestamp,
        }


@dataclass
class RuntimeResult:
    ok: bool
    text: str = ""
    external_session_id: str = ""
    events: list[RuntimeEvent] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""
    usage: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "text": self.text,
            "external_session_id": self.external_session_id,
            "events": [event.to_dict() for event in self.events],
            "tool_calls": [dict(item) for item in self.tool_calls],
            "error": self.error,
            "usage": dict(self.usage),
        }


class AgentRuntime(ABC):
    """What a role session needs from a runtime. Small on purpose."""

    name: str = ""

    @abstractmethod
    def available(self) -> bool:
        """True when this runtime can accept work now."""

    @abstractmethod
    def start_session(self, request: RuntimeRequest) -> str:
        """Create an external session and return its id."""

    @abstractmethod
    def run(
        self,
        request: RuntimeRequest,
        token: CancellationToken | None = None,
        on_event: EventSink | None = None,
    ) -> RuntimeResult:
        """Run one prompt to completion. Never raises for a provider error."""

    @abstractmethod
    def cancel(self, external_id: str) -> bool:
        """Ask the runtime to stop a session. Best effort, never raises."""

    def close(self) -> None:
        """Release resources. Idempotent."""


class FakeRuntime(AgentRuntime):
    """Deterministic runtime for tests and for offline demonstrations.

    Its replies come from the request: ``metadata["reply"]``, then a queue of
    scripted replies, then a scripted callable. It never calls a network or a
    model. It is never enabled by default in a production configuration.
    """

    name = "fake"

    def __init__(
        self,
        *,
        replies: Sequence[str] | None = None,
        responder: Callable[[RuntimeRequest], str] | None = None,
        fail: str = "",
        available: bool = True,
        delay: float = 0.0,
    ) -> None:
        self._replies = list(replies or [])
        self._responder = responder
        self._fail = fail
        self._available = available
        self._delay = max(0.0, delay)
        self.requests: list[RuntimeRequest] = []
        self.started: list[str] = []
        self.cancelled: list[str] = []
        self._lock = threading.Lock()
        self._next = 0

    def available(self) -> bool:
        return self._available

    def start_session(self, request: RuntimeRequest) -> str:
        session_id = f"fake-session-{len(self.started) + 1}"
        with self._lock:
            self.started.append(session_id)
        return session_id

    def run(
        self,
        request: RuntimeRequest,
        token: CancellationToken | None = None,
        on_event: EventSink | None = None,
    ) -> RuntimeResult:
        with self._lock:
            self.requests.append(request)
        if on_event is not None:
            on_event(RuntimeEvent(kind="started", text=request.role))
        if self._delay and token is not None:
            if not token.wait(self._delay):
                return RuntimeResult(
                    ok=False, error="cancelled", external_session_id=request.session_id
                )
        elif self._delay:
            time.sleep(self._delay)
        if token is not None and token.cancelled:
            return RuntimeResult(
                ok=False, error="cancelled", external_session_id=request.session_id
            )
        if self._fail:
            return RuntimeResult(
                ok=False,
                error=self._fail,
                external_session_id=request.session_id,
            )
        text = str(request.metadata.get("reply") or "")
        if not text:
            with self._lock:
                if self._next < len(self._replies):
                    text = self._replies[self._next]
                    self._next += 1
        if not text and self._responder is not None:
            text = self._responder(request)
        if on_event is not None:
            on_event(RuntimeEvent(kind="text", text=text))
        return RuntimeResult(
            ok=bool(text),
            text=text,
            external_session_id=request.session_id or self.start_session(request),
            error="" if text else "the fake runtime has no reply",
        )

    def cancel(self, external_id: str) -> bool:
        with self._lock:
            self.cancelled.append(external_id)
        return True


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class OpenCodeServer:
    """A local ``opencode serve`` process, started for one workspace."""

    def __init__(
        self,
        *,
        command: str = "opencode",
        workspace: str = "",
        password: str = "",
        start_timeout: float = 30.0,
    ) -> None:
        self.command = command
        self.workspace = workspace
        self.password = password
        self.start_timeout = start_timeout
        self.port = 0
        self.process: subprocess.Popen[bytes] | None = None
        self.base_url = ""

    def start(self) -> str:
        if self.process is not None:
            return self.base_url
        executable = shutil.which(self.command)
        if not executable:
            raise RuntimeUnavailable(
                f"the {self.command!r} command was not found on PATH; install "
                "OpenCode (npm install -g opencode-ai) or set "
                "ULTRON_OPENCODE_COMMAND"
            )
        self.port = _free_port()
        env = dict(os.environ)
        if self.password:
            env["OPENCODE_SERVER_PASSWORD"] = self.password
            env.setdefault("OPENCODE_SERVER_USERNAME", "opencode")
        try:
            self.process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
                [
                    executable,
                    "serve",
                    "--port",
                    str(self.port),
                    "--hostname",
                    "127.0.0.1",
                ],
                cwd=self.workspace or None,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as exc:
            raise RuntimeUnavailable(f"could not start opencode serve: {exc}") from exc
        self.base_url = f"http://127.0.0.1:{self.port}"
        deadline = time.monotonic() + self.start_timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                stderr = b""
                if self.process.stderr is not None:
                    stderr = self.process.stderr.read()[:2000]
                raise RuntimeUnavailable(
                    "opencode serve exited during start-up: "
                    + stderr.decode("utf-8", "replace")
                )
            try:
                response = httpx.get(f"{self.base_url}/global/health", timeout=2.0)
                if response.status_code == 200:
                    return self.base_url
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
        self.stop()
        raise RuntimeUnavailable(
            f"opencode serve did not become healthy at {self.base_url} within "
            f"{self.start_timeout:.0f} s"
        )

    def stop(self) -> None:
        process, self.process = self.process, None
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)

    def __enter__(self) -> "OpenCodeServer":
        self.start()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.stop()


class OpenCodeRuntime(AgentRuntime):
    """OpenCode HTTP adapter. One instance serves one workspace."""

    name = "opencode"

    def __init__(
        self,
        base_url: str,
        *,
        password: str = "",
        username: str = "opencode",
        command: str = "opencode",
        workspace: str = "",
        start_server: bool = False,
        timeout: float = 900.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.password = password
        self.username = username
        self.command = command
        self.workspace = workspace
        self.start_server = start_server
        self.timeout = timeout
        self._transport = transport
        self._server: OpenCodeServer | None = None
        self._client: httpx.Client | None = None
        self._lock = threading.Lock()

    # -- transport ------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.password:
            token = base64.b64encode(
                f"{self.username}:{self.password}".encode("utf-8")
            ).decode("ascii")
            headers["Authorization"] = f"Basic {token}"
        return headers

    def _http(self) -> httpx.Client:
        with self._lock:
            if self._client is None:
                if self.start_server and not self.base_url:
                    server = OpenCodeServer(
                        command=self.command,
                        workspace=self.workspace,
                        password=self.password,
                    )
                    self.base_url = server.start()
                    self._server = server
                self._client = httpx.Client(
                    base_url=self.base_url,
                    headers=self._headers(),
                    timeout=httpx.Timeout(self.timeout),
                    transport=self._transport,
                )
            return self._client

    @property
    def active_base_url(self) -> str:
        return self.base_url

    # -- API ------------------------------------------------------------
    def health(self) -> dict[str, Any]:
        response = self._http().get("/global/health")
        if response.status_code != 200:
            raise RuntimeUnavailable(
                f"opencode health check returned {response.status_code}"
            )
        data = response.json()
        if not isinstance(data, Mapping) or not data.get("healthy"):
            raise RuntimeUnavailable("opencode reported that it is not healthy")
        return dict(data)

    def available(self) -> bool:
        try:
            self.health()
            return True
        except (RuntimeUnavailable, httpx.HTTPError, ValueError):
            return False

    def start_session(self, request: RuntimeRequest) -> str:
        payload: dict[str, Any] = {
            "title": f"OpenUltron {request.role} {request.mission_id}".strip()
        }
        response = self._http().post("/session", json=payload)
        if response.status_code >= 400:
            raise RuntimeUnavailable(
                f"opencode could not create a session ({response.status_code}): "
                f"{response.text[:400]}"
            )
        data = response.json()
        session_id = str((data or {}).get("id") or "")
        if not session_id:
            raise RuntimeUnavailable("opencode returned a session without an id")
        return session_id

    def _parts_of(self, payload: Mapping[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        text_chunks: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        raw_parts = payload.get("parts")
        if not isinstance(raw_parts, list):
            raw_parts = []
        for part in raw_parts:
            if not isinstance(part, Mapping):
                continue
            kind = part.get("type")
            if kind == "text":
                text_chunks.append(str(part.get("text") or ""))
            elif kind == "tool":
                tool_calls.append(
                    {
                        "tool": part.get("tool"),
                        "status": part.get("state", {}).get("status")
                        if isinstance(part.get("state"), Mapping)
                        else None,
                        "call_id": part.get("callID"),
                    }
                )
        return "".join(text_chunks).strip(), tool_calls

    def run(
        self,
        request: RuntimeRequest,
        token: CancellationToken | None = None,
        on_event: EventSink | None = None,
    ) -> RuntimeResult:
        session_id = request.session_id
        try:
            if not session_id:
                session_id = self.start_session(request)
            if on_event is not None:
                on_event(RuntimeEvent(kind="started", text=request.role))
            payload: dict[str, Any] = {
                "parts": [{"type": "text", "text": request.prompt}],
            }
            if request.system_prompt:
                payload["system"] = request.system_prompt
            if request.provider and request.model:
                payload["model"] = {
                    "providerID": request.provider,
                    "modelID": request.model,
                }
            if token is not None:
                token.raise_if_cancelled()
            response = self._http().post(f"/session/{session_id}/message", json=payload)
        except Cancelled as exc:
            return RuntimeResult(
                ok=False, error=str(exc), external_session_id=session_id
            )
        except httpx.TimeoutException:
            self.cancel(session_id)
            return RuntimeResult(
                ok=False,
                error=f"opencode did not answer within {self.timeout:.0f} s",
                external_session_id=session_id,
            )
        except httpx.HTTPError as exc:
            return RuntimeResult(
                ok=False,
                error=f"opencode is not reachable at {self.base_url}: {exc}",
                external_session_id=session_id,
            )
        except RuntimeUnavailable as exc:
            return RuntimeResult(ok=False, error=str(exc) if str(exc) else str(exc))
        if response.status_code >= 400:
            return RuntimeResult(
                ok=False,
                error=(
                    f"opencode returned {response.status_code}: {response.text[:400]}"
                ),
                external_session_id=session_id,
            )
        try:
            data = response.json()
        except ValueError:
            return RuntimeResult(
                ok=False,
                error="opencode returned a non-JSON response",
                external_session_id=session_id,
            )
        if not isinstance(data, Mapping):
            return RuntimeResult(
                ok=False,
                error="opencode returned an unexpected response shape",
                external_session_id=session_id,
            )
        text, tool_calls = self._parts_of(data)
        info = data.get("info") if isinstance(data.get("info"), Mapping) else {}
        error = ""
        if info.get("error") and isinstance(info.get("error"), Mapping):
            error = str(
                info["error"].get("data", {}).get("message")
                if isinstance(info["error"].get("data"), Mapping)
                else info["error"]
            )
        if on_event is not None and text:
            on_event(RuntimeEvent(kind="text", text=text))
        return RuntimeResult(
            ok=bool(text) and not error,
            text=text,
            external_session_id=session_id,
            tool_calls=tool_calls,
            error=error or ("" if text else "opencode returned no text"),
            usage=dict(info.get("tokens") or {})
            if isinstance(info.get("tokens"), Mapping)
            else {},
        )

    def cancel(self, external_id: str) -> bool:
        if not external_id:
            return False
        try:
            response = self._http().post(f"/session/{external_id}/abort")
            return response.status_code == 200
        except (httpx.HTTPError, RuntimeUnavailable):
            return False

    def close(self) -> None:
        with self._lock:
            client, self._client = self._client, None
            server, self._server = self._server, None
        if client is not None:
            client.close()
        if server is not None:
            server.stop()


def build_runtime(
    name: str,
    *,
    base_url: str = "http://127.0.0.1:4096",
    command: str = "opencode",
    password_env: str = "OPENCODE_SERVER_PASSWORD",
    workspace: str = "",
    start_server: bool = False,
    timeout: float = 900.0,
) -> AgentRuntime | None:
    """The runtime named by configuration, or ``None`` when unset."""
    if name == "opencode":
        return OpenCodeRuntime(
            base_url=base_url,
            password=os.environ.get(password_env, ""),
            command=command,
            workspace=workspace,
            start_server=start_server,
            timeout=timeout,
        )
    if name == "fake":
        return FakeRuntime()
    return None


__all__ = [
    "AgentRuntime",
    "CancellationToken",
    "Cancelled",
    "EventSink",
    "FakeRuntime",
    "OpenCodeRuntime",
    "OpenCodeServer",
    "RuntimeEvent",
    "RuntimeRequest",
    "RuntimeResult",
    "RuntimeUnavailable",
    "RuntimeError_",
    "build_runtime",
]
