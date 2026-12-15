"""A threaded HTTP stub for Magnitude's loopback inference API.

It serves GET /inference/v1/models and POST /inference/v1/chat/completions so
tests can run the real MagnitudeProvider over TCP without a model or network.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable


class MagnitudeStub:
    """One local stub server with a scripted reply queue and request log."""

    def __init__(
        self,
        *,
        models: list[dict[str, Any]] | None = None,
        replies: list[str] | None = None,
        responder: Callable[[dict[str, Any]], str] | None = None,
        status: int = 200,
        body: str | None = None,
        delay: float = 0.0,
    ) -> None:
        self.models = models if models is not None else []
        self.replies = list(replies or [])
        self.responder = responder
        self.status = status
        self.body = body
        self.delay = delay
        self.requests: list[tuple[str, str, dict[str, Any]]] = []
        self.headers: list[dict[str, str]] = []
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/inference/v1"

    def next_reply(self, payload: dict[str, Any]) -> str:
        with self._lock:
            if self.responder is not None:
                return self.responder(payload)
            if self.replies:
                return self.replies.pop(0)
        return json.dumps(
            {
                "intent": "answer",
                "operations": [],
                "answer": "I don't have enough context to act on that.",
                "clarification_required": False,
                "clarification_question": None,
            }
        )

    def start(self) -> "MagnitudeStub":
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send(self, status: int, payload: Any) -> None:
                raw = (
                    payload.encode("utf-8")
                    if isinstance(payload, str)
                    else json.dumps(payload).encode("utf-8")
                )
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802 - http.server API
                with stub._lock:
                    stub.requests.append(
                        ("GET", self.path, {})
                    )
                    stub.headers.append(dict(self.headers))
                if self.path == "/inference/v1/models":
                    self._send(200, {"object": "list", "data": stub.models})
                    return
                self._send(404, {"error": "not found"})

            def do_POST(self) -> None:  # noqa: N802 - http.server API
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except ValueError:
                    payload = {}
                with stub._lock:
                    stub.requests.append(("POST", self.path, payload))
                    stub.headers.append(dict(self.headers))
                if stub.delay:
                    import time

                    time.sleep(stub.delay)
                if self.path != "/inference/v1/chat/completions":
                    self._send(404, {"error": "not found"})
                    return
                if stub.status != 200:
                    self._send(
                        stub.status,
                        stub.body
                        if stub.body is not None
                        else {"error": "generation failed"},
                    )
                    return
                text = stub.next_reply(payload)
                self._send(
                    200,
                    {
                        "id": "chatcmpl-stub",
                        "object": "chat.completion",
                        "model": payload.get("model"),
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": text},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {
                            "prompt_tokens": 40,
                            "completion_tokens": 12,
                            "total_tokens": 52,
                        },
                        "timings": {"time_to_first_token_ms": 120.0},
                    },
                )

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        server, self._server = self._server, None
        thread, self._thread = self._thread, None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)

    def __enter__(self) -> "MagnitudeStub":
        return self.start()

    def __exit__(self, *exc_info: Any) -> None:
        self.stop()


__all__ = ["MagnitudeStub"]
