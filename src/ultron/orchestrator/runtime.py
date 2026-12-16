"""Agent runtime boundary and the OpenCode adapter.

OpenUltron owns sessions, policy and state. A runtime only executes a role
prompt and returns text, tool events and an external session id. The OpenCode
adapter talks to the v2 HTTP API of OpenCode 2.x (``GET /api/info``,
``POST /api/session``, ``POST /api/session/:id/prompt``,
``POST /api/experimental/session/:id/wait``,
``GET /api/session/:id/message``, ``POST /api/session/:id/interrupt``); it
never drives a terminal with keystrokes.

The adapter follows the OpenAPI document the server publishes at
``/openapi.json``. No method is invented: if the server answers an unknown
route, the adapter reports the status and body instead of guessing. When no
URL is configured, the adapter asks the OpenCode CLI (``service status``) for
the running service and reads the Basic-auth password from the environment or
OpenCode's ``service.json``.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import httpx

from ultron.orchestrator.models import OrchestratorError

logger = logging.getLogger(__name__)

EventSink = Callable[["RuntimeEvent"], None]
RESEARCH_EVIDENCE_FILE = "evidence.txt"


class RuntimeError_(OrchestratorError):
    """The runtime cannot be used right now."""


class RuntimeUnavailable(RuntimeError_):
    """The runtime is not installed, not reachable or not healthy."""

    def __init__(self, message: str = "", *, retry_after_seconds: float = 0.0) -> None:
        super().__init__(message)
        self.retry_after_seconds = max(0.0, float(retry_after_seconds or 0.0))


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
    retry_after_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "text": self.text,
            "external_session_id": self.external_session_id,
            "events": [event.to_dict() for event in self.events],
            "tool_calls": [dict(item) for item in self.tool_calls],
            "error": self.error,
            "usage": dict(self.usage),
            "retry_after_seconds": self.retry_after_seconds,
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


def opencode_service_file() -> Path:
    """The OpenCode Desktop service file that holds the Basic-auth password."""
    raw = os.environ.get("OPENCODE_SERVICE_FILE", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".config" / "opencode" / "service.json"


def read_opencode_service_password() -> str:
    path = opencode_service_file()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if isinstance(data, Mapping):
        value = data.get("password")
        if isinstance(value, str):
            return value.strip()
    return ""


def resolve_opencode_password(explicit: str = "") -> str:
    """Password for the OpenCode v2 service.

    Order: explicit value, OPENCODE_PASSWORD, OPENCODE_SERVER_PASSWORD, then
    the password OpenCode Desktop writes to ``~/.config/opencode/service.json``.
    """
    for candidate in (
        explicit,
        os.environ.get("OPENCODE_PASSWORD", ""),
        os.environ.get("OPENCODE_SERVER_PASSWORD", ""),
    ):
        if candidate:
            return candidate
    return read_opencode_service_password()


def _bundled_opencode_cli() -> str | None:
    """The CLI shipped inside OpenCode Desktop, when it is installed."""
    names = (
        ("opencode-cli.exe", "opencode.exe")
        if os.name == "nt"
        else ("opencode-cli", "opencode")
    )
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        root = Path(appdata) / "ai.opencode.desktop" / "cli"
        if root.is_dir():
            try:
                folders = sorted(
                    (item for item in root.iterdir() if item.is_dir()),
                    key=lambda item: item.stat().st_mtime,
                    reverse=True,
                )
            except OSError:
                folders = []
            for folder in folders:
                for name in names:
                    candidate = folder / name
                    if candidate.is_file():
                        return str(candidate)
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        resources = Path(local) / "Programs" / "ai.opencode.desktop" / "resources"
        for name in names:
            candidate = resources / name
            if candidate.is_file():
                return str(candidate)
    return None


def find_opencode_cli(command: str = "") -> str | None:
    """Locate the opencode CLI: PATH, an explicit path, or OpenCode Desktop."""
    name = (command or "opencode").strip() or "opencode"
    found = shutil.which(name)
    if found:
        return found
    candidate = Path(name).expanduser()
    if candidate.is_file():
        return str(candidate)
    if name in {"opencode", "opencode-cli", "opencode.exe", "opencode-cli.exe"}:
        return _bundled_opencode_cli()
    return None


_URL_RE = re.compile(r"https?://[^\s'\"<>]+")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def discover_opencode_service(command: str = "") -> tuple[str, str]:
    """Find the running OpenCode service URL and password.

    Asks the OpenCode CLI (``service status``) for the URL the background
    service listens on. OpenCode Desktop picks a random loopback port on each
    start, so discovery is preferred over a fixed URL. Returns
    ``("", password)`` when no CLI or no running service is found.
    """
    password = resolve_opencode_password()
    cli = find_opencode_cli(command)
    if not cli:
        return "", password
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [cli, "service", "status"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return "", password
    output = _ANSI_RE.sub(
        "", f"{completed.stdout or ''}\n{completed.stderr or ''}"
    )
    match = _URL_RE.search(output)
    if not match:
        return "", password
    return match.group(0).rstrip("/.,;)"), password


def _basic_auth_headers(password: str, username: str = "opencode") -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if password:
        token = base64.b64encode(
            f"{username}:{password}".encode("utf-8")
        ).decode("ascii")
        headers["Authorization"] = f"Basic {token}"
    return headers


def _log_tail(path: Path, limit: int = 2000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-limit:].strip()
    except OSError:
        return ""


class OpenCodeServer:
    """A private ``opencode serve`` (v2) process, started for one workspace."""

    def __init__(
        self,
        *,
        command: str = "opencode",
        workspace: str = "",
        password: str = "",
        start_timeout: float = 30.0,
        evidence_only: bool = False,
    ) -> None:
        self.command = command
        self.workspace = workspace
        self.password = password or secrets.token_urlsafe(32)
        self.start_timeout = start_timeout
        self.evidence_only = evidence_only
        self.port = 0
        self.process: subprocess.Popen[bytes] | None = None
        self.base_url = ""
        self._log_path: Path | None = None
        self._log_file: Any = None

    def start(self) -> str:
        if self.process is not None:
            return self.base_url
        executable = find_opencode_cli(self.command)
        if not executable:
            raise RuntimeUnavailable(
                f"the {self.command!r} command was not found; install OpenCode "
                "Desktop/CLI or set ULTRON_OPENCODE_COMMAND"
            )
        self.port = _free_port()
        env = dict(os.environ)
        if self.evidence_only:
            env["OPENCODE_CONFIG_CONTENT"] = json.dumps(
                {
                    "permissions": [
                        {"action": "*", "resource": "*", "effect": "deny"},
                        {
                            "action": "read",
                            "resource": RESEARCH_EVIDENCE_FILE,
                            "effect": "allow",
                        },
                    ]
                }
            )
        env["OPENCODE_PASSWORD"] = self.password
        env["OPENCODE_SERVER_PASSWORD"] = self.password
        self._log_path = Path(tempfile.gettempdir()) / (
            f"openultron-opencode-{self.port}.log"
        )
        try:
            self._log_file = open(self._log_path, "wb")
            stdout: Any = self._log_file
        except OSError:
            self._log_path = None
            stdout = subprocess.DEVNULL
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
                stdout=stdout,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            self._close_log()
            raise RuntimeUnavailable(f"could not start opencode serve: {exc}") from exc
        self.base_url = f"http://127.0.0.1:{self.port}"
        headers = _basic_auth_headers(self.password)
        deadline = time.monotonic() + self.start_timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                tail = _log_tail(self._log_path) if self._log_path else ""
                self.stop()
                raise RuntimeUnavailable(
                    "opencode serve exited during start-up: " + tail
                )
            try:
                response = httpx.get(
                    f"{self.base_url}/api/info",
                    headers=headers,
                    timeout=2.0,
                )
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

    def _close_log(self) -> None:
        handle, self._log_file = self._log_file, None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass

    def stop(self) -> None:
        process, self.process = self.process, None
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        self._close_log()
        if self._log_path is not None:
            try:
                self._log_path.unlink()
            except OSError:
                pass
            self._log_path = None

    def __enter__(self) -> "OpenCodeServer":
        self.start()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.stop()


def _tool_calls_of(parts: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for part in parts:
        if not isinstance(part, Mapping) or part.get("type") != "tool":
            continue
        state = part.get("state") if isinstance(part.get("state"), Mapping) else {}
        calls.append(
            {
                "tool": str(part.get("name") or part.get("tool") or "unknown"),
                "status": str(state.get("status") or part.get("status") or ""),
                "call_id": str(part.get("id") or part.get("callID") or ""),
            }
        )
    return calls


def _retry_after_seconds(error: Any) -> float:
    """Provider reset delay in seconds from an OpenCode error payload."""
    if not isinstance(error, Mapping):
        return 0.0
    raw = error.get("retryAfterMs", error.get("retry_after_ms"))
    try:
        milliseconds = float(raw or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, milliseconds / 1000.0) if milliseconds > 0 else 0.0


def _parse_transcript(
    messages: Sequence[Mapping[str, Any]],
) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    """Read one finished OpenCode v2 turn from the transcript.

    Returns ``(text, tool_calls, usage)``. Raises ``RuntimeUnavailable`` when
    the turn is incomplete, failed or malformed, so a partial reply is never
    reported as success.
    """
    terminal: Mapping[str, Any] | None = None
    final: Mapping[str, Any] | None = None
    turn_parts: list[Mapping[str, Any]] = []
    for message in messages:
        if not isinstance(message, Mapping):
            raise RuntimeUnavailable("opencode returned an invalid transcript entry")
        kind = message.get("type")
        if kind == "idle":
            terminal = message
            continue
        if kind != "assistant":
            continue
        terminal = None
        final = message
        content = message.get("content")
        if not isinstance(content, list):
            raise RuntimeUnavailable("opencode returned invalid assistant content")
        turn_parts.extend(item for item in content if isinstance(item, Mapping))
    if terminal is None:
        raise RuntimeUnavailable("opencode returned an incomplete turn transcript")
    if terminal.get("outcome") != "succeeded" or terminal.get("error"):
        error = terminal.get("error")
        if isinstance(error, Mapping):
            detail = str(error.get("message") or "Turn failed")
        elif error:
            detail = str(error)
        else:
            detail = f"Turn {terminal.get('outcome') or 'did not complete'}"
        raise RuntimeUnavailable(
            f"opencode failed: {detail}",
            retry_after_seconds=_retry_after_seconds(error),
        )
    if final is None:
        raise RuntimeUnavailable("opencode completed without an assistant reply")
    if final.get("error") or final.get("finish") in ("error", "content-filter"):
        error = final.get("error")
        detail = (
            str(error.get("message") or "Assistant generation failed")
            if isinstance(error, Mapping)
            else str(error or "Assistant generation failed")
        )
        raise RuntimeUnavailable(
            f"opencode assistant failed: {detail}",
            retry_after_seconds=_retry_after_seconds(error),
        )
    if final.get("finish") not in ("stop", "length", "tool-calls"):
        raise RuntimeUnavailable("opencode returned an unfinished assistant reply")
    content = final.get("content")
    text = "".join(
        str(part.get("text") or "")
        for part in (content if isinstance(content, list) else [])
        if isinstance(part, Mapping) and part.get("type") == "text"
    ).strip()
    if not text:
        raise RuntimeUnavailable("opencode completed without assistant text")
    tokens = final.get("tokens") or final.get("usage")
    usage = dict(tokens) if isinstance(tokens, Mapping) else {}
    return text, _tool_calls_of(turn_parts), usage


def agent_for_role(role: str) -> str:
    """OpenCode agent id for an OpenUltron role."""
    return "build" if role == "implementer" else "plan"


class OpenCodeRuntime(AgentRuntime):
    """OpenCode v2 HTTP adapter. One instance serves one workspace."""

    name = "opencode"

    def __init__(
        self,
        base_url: str = "",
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
        return _basic_auth_headers(self.password, self.username)

    def _http(self) -> httpx.Client:
        with self._lock:
            if self._client is None:
                if self.start_server and not self.base_url:
                    if not self.password:
                        self.password = secrets.token_urlsafe(32)
                    server = OpenCodeServer(
                        command=self.command,
                        workspace=self.workspace,
                        password=self.password,
                    )
                    self.base_url = server.start()
                    self._server = server
                elif not self.base_url:
                    url, discovered_password = discover_opencode_service(self.command)
                    if not url:
                        raise RuntimeUnavailable(
                            "no running OpenCode service was found; start "
                            "OpenCode Desktop, set ULTRON_OPENCODE_URL, or set "
                            "ULTRON_OPENCODE_START_SERVER=1"
                        )
                    self.base_url = url
                    if not self.password:
                        self.password = discovered_password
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
        try:
            response = self._http().get("/api/info")
        except httpx.HTTPError as exc:
            raise RuntimeUnavailable(
                f"opencode is not reachable at {self.base_url}: {exc}"
            ) from exc
        if response.status_code == 401:
            raise RuntimeUnavailable(
                "opencode rejected the service password (401 Unauthorized)"
            )
        if response.status_code != 200:
            raise RuntimeUnavailable(
                f"opencode health check returned {response.status_code}"
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise RuntimeUnavailable(
                "opencode returned a non-JSON health response"
            ) from exc
        if not isinstance(data, Mapping):
            raise RuntimeUnavailable("opencode returned an unexpected health response")
        return {
            "healthy": True,
            "version": str(data.get("version") or ""),
            "url": self.base_url,
        }

    def available(self) -> bool:
        try:
            self.health()
            return True
        except (RuntimeUnavailable, httpx.HTTPError, ValueError):
            return False

    def start_session(self, request: RuntimeRequest) -> str:
        payload: dict[str, Any] = {
            "title": f"OpenUltron {request.role} {request.mission_id}".strip(),
            "agent": agent_for_role(request.role),
        }
        if request.provider and request.model:
            payload["model"] = {
                "providerID": request.provider,
                "id": request.model,
            }
        workspace = request.workspace or self.workspace
        if workspace:
            payload["location"] = {
                "directory": str(Path(workspace).expanduser().resolve())
            }
        try:
            response = self._http().post("/api/session", json=payload)
        except httpx.HTTPError as exc:
            raise RuntimeUnavailable(
                f"opencode is not reachable at {self.base_url}: {exc}"
            ) from exc
        if response.status_code >= 400:
            raise RuntimeUnavailable(
                f"opencode could not create a session ({response.status_code}): "
                f"{response.text[:400]}"
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise RuntimeUnavailable(
                "opencode returned a non-JSON session response"
            ) from exc
        session_id = ""
        if isinstance(data, Mapping):
            inner = data.get("data")
            if isinstance(inner, Mapping):
                session_id = str(inner.get("id") or "")
            if not session_id:
                session_id = str(data.get("id") or "")
        if not session_id:
            raise RuntimeUnavailable("opencode returned a session without an id")
        return session_id

    def _fetch_messages(self, session_id: str) -> list[dict[str, Any]]:
        client = self._http()
        messages: list[dict[str, Any]] = []
        params: dict[str, Any] = {"order": "asc", "limit": 200}
        seen_cursors: set[str] = set()
        while True:
            try:
                response = client.get(
                    f"/api/session/{session_id}/message", params=params
                )
            except httpx.HTTPError as exc:
                raise RuntimeUnavailable(
                    f"opencode is not reachable at {self.base_url}: {exc}"
                ) from exc
            if response.status_code >= 400:
                raise RuntimeUnavailable(
                    f"opencode returned {response.status_code} for the transcript: "
                    f"{response.text[:300]}"
                )
            try:
                body = response.json()
            except ValueError as exc:
                raise RuntimeUnavailable(
                    "opencode returned a non-JSON transcript"
                ) from exc
            page = body.get("data") if isinstance(body, Mapping) else None
            if not isinstance(page, list) or any(
                not isinstance(item, Mapping) for item in page
            ):
                raise RuntimeUnavailable("opencode returned an invalid transcript")
            messages.extend(dict(item) for item in page)
            if not page:
                return messages
            cursor = body.get("cursor") if isinstance(body, Mapping) else None
            if not isinstance(cursor, Mapping):
                return messages
            next_cursor = cursor.get("next")
            if next_cursor is None:
                return messages
            if not isinstance(next_cursor, str) or not next_cursor:
                raise RuntimeUnavailable(
                    "opencode returned an invalid transcript cursor"
                )
            if next_cursor in seen_cursors:
                raise RuntimeUnavailable("opencode repeated a transcript cursor")
            seen_cursors.add(next_cursor)
            params = {"cursor": next_cursor, "limit": 200}

    def _wait_for_turn(
        self, session_id: str, token: CancellationToken | None
    ) -> str:
        """Wait for the turn to finish; poll the token so cancel works."""
        client = self._http()
        outcome: dict[str, Any] = {}

        def wait_call() -> None:
            try:
                response = client.post(
                    f"/api/experimental/session/{session_id}/wait"
                )
                outcome["status"] = response.status_code
                outcome["body"] = response.text[:400]
            except httpx.TimeoutException as exc:
                outcome["timeout"] = True
                outcome["error"] = str(exc)
            except httpx.HTTPError as exc:
                outcome["error"] = (
                    f"opencode is not reachable at {self.base_url}: {exc}"
                )
            except Exception as exc:  # noqa: BLE001 - reported as a failed turn
                outcome["error"] = str(exc)

        worker = threading.Thread(target=wait_call, daemon=True)
        worker.start()
        while worker.is_alive():
            if token is not None and token.cancelled:
                self.cancel(session_id)
                worker.join(timeout=1.0)
                return "cancelled"
            worker.join(timeout=0.1)
        if outcome.get("timeout"):
            self.cancel(session_id)
            return f"opencode did not answer within {self.timeout:.0f} s"
        if outcome.get("error"):
            return str(outcome["error"])
        status = int(outcome.get("status") or 0)
        if status >= 400 or status == 0:
            return f"opencode wait returned {status}: {outcome.get('body', '')}"
        return ""

    def run(
        self,
        request: RuntimeRequest,
        token: CancellationToken | None = None,
        on_event: EventSink | None = None,
    ) -> RuntimeResult:
        session_id = request.session_id
        prompt_text = request.prompt
        if request.system_prompt:
            prompt_text = (
                f"{request.system_prompt.strip()}\n\n{request.prompt.strip()}"
            ).strip()
        try:
            if not session_id:
                session_id = self.start_session(request)
            if on_event is not None:
                on_event(RuntimeEvent(kind="started", text=request.role))
            if token is not None:
                token.raise_if_cancelled()
            response = self._http().post(
                f"/api/session/{session_id}/prompt",
                json={"text": prompt_text},
            )
        except Cancelled as exc:
            return RuntimeResult(
                ok=False, error=str(exc), external_session_id=session_id
            )
        except RuntimeUnavailable as exc:
            return RuntimeResult(
                ok=False,
                error=str(exc),
                external_session_id=session_id,
                retry_after_seconds=exc.retry_after_seconds,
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
        if response.status_code >= 400:
            return RuntimeResult(
                ok=False,
                error=f"opencode returned {response.status_code}: "
                f"{response.text[:400]}",
                external_session_id=session_id,
            )
        try:
            wait_error = self._wait_for_turn(session_id, token)
        except RuntimeUnavailable as exc:
            return RuntimeResult(
                ok=False,
                error=str(exc),
                external_session_id=session_id,
                retry_after_seconds=exc.retry_after_seconds,
            )
        if wait_error:
            return RuntimeResult(
                ok=False, error=wait_error, external_session_id=session_id
            )
        if token is not None and token.cancelled:
            self.cancel(session_id)
            return RuntimeResult(
                ok=False, error="cancelled", external_session_id=session_id
            )
        try:
            messages = self._fetch_messages(session_id)
            reply_text, tool_calls, usage = _parse_transcript(messages)
        except RuntimeUnavailable as exc:
            return RuntimeResult(
                ok=False,
                error=str(exc),
                external_session_id=session_id,
                retry_after_seconds=exc.retry_after_seconds,
            )
        if on_event is not None and reply_text:
            on_event(RuntimeEvent(kind="text", text=reply_text))
        return RuntimeResult(
            ok=True,
            text=reply_text,
            external_session_id=session_id,
            tool_calls=tool_calls,
            usage=usage,
        )

    def cancel(self, external_id: str) -> bool:
        if not external_id:
            return False
        try:
            response = self._http().post(f"/api/session/{external_id}/interrupt")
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
    "agent_for_role",
    "discover_opencode_service",
    "find_opencode_cli",
    "opencode_service_file",
    "read_opencode_service_password",
    "resolve_opencode_password",
]
