"""A scripted OpenCode v2 HTTP server for end-to-end tests.

It speaks the routes the real adapter uses against OpenCode 2.5.x:

* ``GET /api/info`` -> ``{"version": "stub-opencode", ...}``
* ``POST /api/session`` -> ``{"data": {"id": "...", ...}}``
* ``POST /api/session/{id}/prompt`` -> ``{"data": {"id": "...", "type": "user"}}``
* ``POST /api/experimental/session/{id}/wait`` -> ``204``
* ``GET /api/session/{id}/message`` -> ``{"data": [...], "cursor": {"next": ...}}``
* ``POST /api/session/{id}/interrupt`` -> ``{"interrupted": true}``
* ``DELETE /api/session/{id}`` -> ``204``

When ``password`` is set, every route requires Basic auth with user
``opencode``. The role is read from the prompt text OpenUltron sends (the role
system prompt is prepended to the user prompt in v2). Each role has a queue of
scripted responders, so a test can make the "model" edit the real worktree,
commit to the canonical project, or return a review verdict.
"""

from __future__ import annotations

import base64
import json
import re
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

ROLE_MARKERS = (
    ("You are the Implementer", "implementer"),
    ("You are the Reviewer", "reviewer"),
    ("You are the Supervisor", "supervisor"),
)

WORKSPACE_PATTERN = re.compile(r"Work only inside (.+?)\.\n")


@dataclass
class StubCall:
    role: str
    prompt: str
    system: str
    model: dict[str, Any]
    session_id: str
    agent: str = ""
    location: dict[str, Any] = field(default_factory=dict)


Responder = Callable[[StubCall], str]


def workspace_of(call: StubCall) -> Path:
    """The worktree the implementer was told to stay inside."""
    match = WORKSPACE_PATTERN.search(call.prompt)
    if match is None:
        raise AssertionError(
            f"the implementer prompt did not name its workspace: {call.prompt[:300]!r}"
        )
    return Path(match.group(1).strip())


def write_in_workspace(call: StubCall, name: str, text: str) -> Path:
    target = workspace_of(call) / name
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    return target


class StubOpenCode:
    """A threaded v2 stub server with a per-role reply queue."""

    def __init__(self, *, password: str = "") -> None:
        self.password = password
        self.handlers: dict[str, list[Responder]] = {
            "supervisor": [],
            "implementer": [],
            "reviewer": [],
        }
        self.calls: list[StubCall] = []
        self.sessions: list[str] = []
        self.session_meta: dict[str, dict[str, Any]] = {}
        self.messages: dict[str, list[dict[str, Any]]] = {}
        self.unscripted: list[str] = []
        self._lock = threading.Lock()
        self._counter = 0
        self._message_counter = 0
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    # -- lifecycle -------------------------------------------------------
    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    # -- scripting -------------------------------------------------------
    def on(self, role: str, responder: Responder) -> "StubOpenCode":
        with self._lock:
            self.handlers.setdefault(role, []).append(responder)
        return self

    def script(self, role: str, text: str) -> "StubOpenCode":
        return self.on(role, lambda call: text)

    def calls_for(self, role: str) -> list[StubCall]:
        with self._lock:
            return [call for call in self.calls if call.role == role]

    # -- server ----------------------------------------------------------
    def _next_responder(self, role: str) -> Responder | None:
        with self._lock:
            queue = self.handlers.setdefault(role, [])
            if not queue:
                self.unscripted.append(role)
                return None
            return queue.pop(0)

    def _next_message_id(self, prefix: str) -> str:
        with self._lock:
            self._message_counter += 1
            return f"msg_{prefix}_{self._message_counter:04d}"

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:  # noqa: A002
                return

            def _send(self, status: int, payload: Any = None) -> None:
                if payload is None or status == 204:
                    self.send_response(status)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _allowed(self) -> bool:
                if not stub.password:
                    return True
                expected = "Basic " + base64.b64encode(
                    f"opencode:{stub.password}".encode("utf-8")
                ).decode("ascii")
                return self.headers.get("Authorization") == expected

            def _reject_if_unauthorized(self) -> bool:
                if self._allowed():
                    return False
                self._send(401, {"error": "Authentication required"})
                return True

            def _read_payload(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    payload = json.loads(raw or b"{}")
                except ValueError:
                    payload = {}
                return payload if isinstance(payload, dict) else {}

            def do_GET(self) -> None:  # noqa: N802 - http.server API
                if self._reject_if_unauthorized():
                    return
                parsed = urlsplit(self.path)
                path = parsed.path
                if path == "/api/info":
                    self._send(
                        200, {"version": "stub-opencode", "urls": [stub.url]}
                    )
                    return
                if path.startswith("/api/session/") and path.endswith("/message"):
                    self._messages(path, parse_qs(parsed.query))
                    return
                self._send(404, {"error": f"no route {path}"})

            def do_POST(self) -> None:  # noqa: N802 - http.server API
                if self._reject_if_unauthorized():
                    return
                path = urlsplit(self.path).path
                payload = self._read_payload()
                if path == "/api/session":
                    with stub._lock:
                        stub._counter += 1
                        session_id = f"stub-session-{stub._counter}"
                        stub.sessions.append(session_id)
                        meta = {
                            "id": session_id,
                            "title": payload.get("title"),
                            "agent": payload.get("agent") or "",
                            "model": payload.get("model") or {},
                            "location": payload.get("location") or {},
                        }
                        stub.session_meta[session_id] = meta
                        stub.messages[session_id] = []
                    self._send(200, {"data": meta})
                    return
                parts = path.split("/")
                if (
                    len(parts) == 5
                    and parts[1] == "api"
                    and parts[2] == "session"
                    and parts[4] == "prompt"
                ):
                    self._prompt(parts[3], payload)
                    return
                if (
                    len(parts) == 5
                    and parts[1] == "api"
                    and parts[2] == "session"
                    and parts[4] == "interrupt"
                ):
                    self._send(200, {"interrupted": True})
                    return
                if (
                    len(parts) == 6
                    and parts[1] == "api"
                    and parts[2] == "experimental"
                    and parts[3] == "session"
                    and parts[5] == "wait"
                ):
                    if parts[4] in stub.session_meta:
                        self._send(204)
                    else:
                        self._send(404, {"error": "unknown session"})
                    return
                self._send(404, {"error": f"no route {path}"})

            def do_DELETE(self) -> None:  # noqa: N802 - http.server API
                if self._reject_if_unauthorized():
                    return
                path = urlsplit(self.path).path
                parts = path.split("/")
                if (
                    len(parts) == 4
                    and parts[1] == "api"
                    and parts[2] == "session"
                ):
                    with stub._lock:
                        stub.session_meta.pop(parts[3], None)
                        stub.messages.pop(parts[3], None)
                    self._send(204)
                    return
                self._send(404, {"error": f"no route {path}"})

            def _prompt(self, session_id: str, payload: dict[str, Any]) -> None:
                with stub._lock:
                    meta = dict(stub.session_meta.get(session_id) or {})
                if not meta:
                    self._send(404, {"error": f"unknown session {session_id}"})
                    return
                text = str(payload.get("text") or "")
                role = "supervisor"
                for marker, name in ROLE_MARKERS:
                    if marker in text:
                        role = name
                        break
                call = StubCall(
                    role=role,
                    prompt=text,
                    system=text,
                    model=dict(meta.get("model") or {}),
                    session_id=session_id,
                    agent=str(meta.get("agent") or ""),
                    location=dict(meta.get("location") or {}),
                )
                with stub._lock:
                    stub.calls.append(call)
                user = {
                    "id": stub._next_message_id("user"),
                    "sessionID": session_id,
                    "type": "user",
                    "payload": {"text": text},
                    "time": {"created": time.time()},
                }
                responder = stub._next_responder(role)
                if responder is None:
                    messages = [
                        user,
                        {
                            "id": stub._next_message_id("idle"),
                            "type": "idle",
                            "outcome": "failed",
                            "error": {"message": f"stub has no reply for {role}"},
                            "time": {"created": time.time()},
                        },
                    ]
                    with stub._lock:
                        stub.messages[session_id] = messages
                    self._send(200, {"data": user})
                    return
                try:
                    reply = responder(call)
                except Exception as exc:  # noqa: BLE001 - surface the test bug
                    self._send(500, {"error": f"{type(exc).__name__}: {exc}"})
                    return
                created = time.time()
                messages = [
                    user,
                    {
                        "id": stub._next_message_id("assistant"),
                        "sessionID": session_id,
                        "type": "assistant",
                        "agent": call.agent or "build",
                        "model": call.model,
                        "content": [{"type": "text", "text": reply}],
                        "finish": "stop",
                        "tokens": {"input": 12, "output": 6},
                        "time": {"created": created, "completed": created + 0.1},
                    },
                    {
                        "id": stub._next_message_id("idle"),
                        "type": "idle",
                        "outcome": "succeeded",
                        "time": {"created": created + 0.2},
                    },
                ]
                with stub._lock:
                    stub.messages[session_id] = messages
                self._send(200, {"data": user})

            def _messages(self, path: str, query: dict[str, list[str]]) -> None:
                session_id = path.split("/")[3]
                with stub._lock:
                    stored = list(stub.messages.get(session_id) or [])
                if session_id not in stub.session_meta:
                    self._send(404, {"error": f"unknown session {session_id}"})
                    return
                cursor = (query.get("cursor") or [""])[0]
                if cursor:
                    order, _, offset_text = cursor.partition(":")
                    offset = int(offset_text or "0")
                else:
                    order = (query.get("order") or ["desc"])[0]
                    offset = 0
                limit = int((query.get("limit") or ["50"])[0] or "50")
                ordered = list(reversed(stored)) if order == "desc" else stored
                page = ordered[offset : offset + max(1, limit)]
                next_offset = offset + len(page)
                next_cursor = (
                    f"{order}:{next_offset}"
                    if page and next_offset < len(ordered)
                    else None
                )
                self._send(
                    200,
                    {
                        "data": page,
                        "cursor": {"previous": None, "next": next_cursor},
                    },
                )

        return Handler


__all__ = [
    "StubCall",
    "StubOpenCode",
    "WORKSPACE_PATTERN",
    "workspace_of",
    "write_in_workspace",
]
