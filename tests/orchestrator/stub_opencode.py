"""A scripted OpenCode-compatible HTTP server for end-to-end tests.

It speaks the same routes the real adapter uses:

* ``GET /global/health`` -> ``{"healthy": true}``
* ``POST /session`` -> ``{"id": "..."}``
* ``POST /session/{id}/message`` -> ``{"parts": [{"type": "text", ...}]}``
* ``POST /session/{id}/abort`` -> ``{}``

The role is read from the system prompt OpenUltron sends. Each role has a
queue of scripted responders, so a test can make the "model" edit the real
worktree, commit to the canonical project, or return a review verdict.
"""

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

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
    """A threaded stub server with a per-role reply queue."""

    def __init__(self) -> None:
        self.handlers: dict[str, list[Responder]] = {
            "supervisor": [],
            "implementer": [],
            "reviewer": [],
        }
        self.calls: list[StubCall] = []
        self.sessions: list[str] = []
        self.unscripted: list[str] = []
        self._lock = threading.Lock()
        self._counter = 0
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

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:  # noqa: A002
                return

            def _send(self, status: int, payload: Any) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802 - http.server API
                if self.path == "/global/health":
                    self._send(200, {"healthy": True, "version": "stub-opencode"})
                    return
                self._send(404, {"error": f"no route {self.path}"})

            def do_POST(self) -> None:  # noqa: N802 - http.server API
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    payload = json.loads(raw or b"{}")
                except ValueError:
                    payload = {}
                if self.path == "/session":
                    with stub._lock:
                        stub._counter += 1
                        session_id = f"stub-session-{stub._counter}"
                        stub.sessions.append(session_id)
                    self._send(200, {"id": session_id})
                    return
                if self.path.startswith("/session/") and self.path.endswith("/message"):
                    self._message(payload)
                    return
                if self.path.startswith("/session/") and self.path.endswith("/abort"):
                    self._send(200, {})
                    return
                self._send(404, {"error": f"no route {self.path}"})

            def _message(self, payload: dict[str, Any]) -> None:
                session_id = self.path.split("/")[2]
                system = str(payload.get("system") or "")
                parts = payload.get("parts")
                prompt = "".join(
                    str(part.get("text") or "")
                    for part in (parts if isinstance(parts, list) else [])
                    if isinstance(part, dict)
                )
                role = "supervisor"
                for marker, name in ROLE_MARKERS:
                    if marker in system:
                        role = name
                        break
                call = StubCall(
                    role=role,
                    prompt=prompt,
                    system=system,
                    model=payload.get("model") or {},
                    session_id=session_id,
                )
                with stub._lock:
                    stub.calls.append(call)
                responder = stub._next_responder(role)
                if responder is None:
                    self._send(
                        200,
                        {
                            "info": {
                                "error": {
                                    "data": {"message": f"stub has no reply for {role}"}
                                }
                            },
                            "parts": [],
                        },
                    )
                    return
                try:
                    text = responder(call)
                except Exception as exc:  # noqa: BLE001 - surface the test bug
                    self._send(500, {"error": f"{type(exc).__name__}: {exc}"})
                    return
                self._send(
                    200,
                    {
                        "info": {
                            "id": f"msg-{len(stub.calls)}",
                            "role": "assistant",
                            "tokens": {"input": 12, "output": 6},
                        },
                        "parts": [{"type": "text", "text": text}],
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
