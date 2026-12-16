"""Contract tests for the OpenCode v2 runtime adapter.

These tests use HTTPX's mock transport, so they exercise the real adapter code
without a model or a running OpenCode service. The live-stub suite covers the
same adapter over real TCP with the scripted OpenCode server.
"""

from __future__ import annotations

import base64
import io
import json
import os
import threading
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from ultron.orchestrator.config import ConfigError, OrchestratorConfig
from ultron.orchestrator.runtime import (
    CancellationToken,
    OpenCodeRuntime,
    OpenCodeServer,
    RuntimeRequest,
    RuntimeUnavailable,
    discover_opencode_service,
    find_opencode_cli,
    resolve_opencode_password,
)

PASSWORD = "s3cret-test-password"


def _auth(password: str = PASSWORD) -> str:
    token = base64.b64encode(f"opencode:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def _assistant(created: int, text: str = "Final answer.", **changes: Any) -> dict:
    return {
        "id": f"msg_a_{created}",
        "type": "assistant",
        "content": [{"type": "text", "text": text}],
        "finish": "stop",
        "tokens": {"input": 10, "output": 2},
        "time": {"created": created},
        **changes,
    }


def _idle(created: int, outcome: str = "succeeded", **changes: Any) -> dict:
    return {
        "id": f"msg_i_{created}",
        "type": "idle",
        "outcome": outcome,
        "time": {"created": created},
        **changes,
    }


class Handler:
    """A minimal authenticated OpenCode v2 HTTP surface."""

    def __init__(
        self,
        messages: list[dict] | None = None,
        *,
        password: str | None = PASSWORD,
    ) -> None:
        self.password = password
        self.messages = (
            messages if messages is not None else [_assistant(2), _idle(3)]
        )
        self.calls: list[httpx.Request] = []
        self.info_status = 200
        self.session_status = 200
        self.prompt_status = 200
        self.wait_status: int | Exception = 204
        self.transcript_status = 200
        self.interrupted = 0
        self.wait_entered = threading.Event()
        self.wait_release: threading.Event | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.password is not None and request.headers.get(
            "authorization"
        ) != _auth(self.password):
            return httpx.Response(401, json={"error": "Authentication required"})
        path = request.url.path
        if path == "/api/info" and request.method == "GET":
            if self.info_status != 200:
                return httpx.Response(self.info_status, json={})
            return httpx.Response(200, json={"version": "2.5.1"})
        if path == "/api/session" and request.method == "POST":
            if self.session_status != 200:
                return httpx.Response(self.session_status, json={"error": "nope"})
            return httpx.Response(200, json={"data": {"id": "ses_test"}})
        if path == "/api/session/ses_test/prompt" and request.method == "POST":
            if self.prompt_status != 200:
                return httpx.Response(self.prompt_status, json={"error": "provider"})
            return httpx.Response(200, json={"data": {"id": "msg_u", "type": "user"}})
        if (
            path == "/api/experimental/session/ses_test/wait"
            and request.method == "POST"
        ):
            self.wait_entered.set()
            if self.wait_release is not None:
                self.wait_release.wait(timeout=5)
            if isinstance(self.wait_status, Exception):
                raise self.wait_status
            return httpx.Response(self.wait_status)
        if path == "/api/session/ses_test/interrupt" and request.method == "POST":
            self.interrupted += 1
            return httpx.Response(200, json={"interrupted": True})
        if path == "/api/session/ses_test/message" and request.method == "GET":
            if self.transcript_status != 200:
                return httpx.Response(self.transcript_status, json={"error": "bad"})
            return httpx.Response(
                200,
                json={"data": self.messages, "cursor": {"next": None}},
            )
        return httpx.Response(404, json={"error": f"no route {request.method} {path}"})


def _runtime(
    handler: Any, *, password: str = PASSWORD, **kwargs: Any
) -> OpenCodeRuntime:
    return OpenCodeRuntime(
        "http://opencode.invalid",
        password=password,
        transport=httpx.MockTransport(handler),
        timeout=kwargs.pop("timeout", 5.0),
        **kwargs,
    )


def _request(**kwargs: Any) -> RuntimeRequest:
    defaults: dict[str, Any] = {
        "role": "implementer",
        "prompt": "Add greet.txt",
        "system_prompt": "You are the Implementer inside OpenUltron.",
        "provider": "opencode",
        "model": "deepseek-v4.1-flash-free",
    }
    defaults.update(kwargs)
    return RuntimeRequest(**defaults)


class TestHealthAndAuth:
    def test_health_authenticates_and_reports_version(self) -> None:
        handler = Handler()
        runtime = _runtime(handler)
        assert runtime.health() == {
            "healthy": True,
            "version": "2.5.1",
            "url": "http://opencode.invalid",
        }
        assert runtime.available() is True
        assert handler.calls[0].url.path == "/api/info"
        assert handler.calls[0].headers["authorization"] == _auth()

    def test_wrong_password_is_not_available(self) -> None:
        handler = Handler()
        runtime = _runtime(handler, password="wrong-password")
        assert runtime.available() is False
        with pytest.raises(RuntimeUnavailable, match="401"):
            runtime.health()

    def test_health_rejects_non_json_and_unexpected_status(self) -> None:
        handler = Handler()
        handler.info_status = 500
        assert _runtime(handler).available() is False

        def html(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html>web page</html>")

        runtime = OpenCodeRuntime(
            "http://opencode.invalid",
            password=PASSWORD,
            transport=httpx.MockTransport(html),
        )
        with pytest.raises(RuntimeUnavailable, match="non-JSON"):
            runtime.health()


class TestSessionAndRun:
    def test_start_session_sends_agent_model_and_location(self, tmp_path) -> None:
        handler = Handler()
        runtime = _runtime(handler)
        request = _request(
            role="implementer",
            workspace=str(tmp_path),
            mission_id="mis_1",
        )
        assert runtime.start_session(request) == "ses_test"
        create = next(c for c in handler.calls if c.url.path == "/api/session")
        payload = json.loads(create.content)
        assert payload["title"] == "OpenUltron implementer mis_1"
        assert payload["agent"] == "build"
        assert payload["model"] == {
            "providerID": "opencode",
            "id": "deepseek-v4.1-flash-free",
        }
        assert payload["location"] == {"directory": str(tmp_path.resolve())}

    def test_read_only_roles_use_the_plan_agent(self, tmp_path) -> None:
        handler = Handler()
        runtime = _runtime(handler, workspace=str(tmp_path))
        for role in ("reviewer", "supervisor"):
            runtime.start_session(_request(role=role))
        creates = [c for c in handler.calls if c.url.path == "/api/session"]
        assert [json.loads(c.content)["agent"] for c in creates] == ["plan", "plan"]
        # Reviewer-style calls pass the workspace on the runtime, not the request.
        assert json.loads(creates[0].content)["location"] == {
            "directory": str(tmp_path.resolve())
        }

    def test_run_posts_combined_prompt_waits_and_parses_reply(self) -> None:
        tool_part = {
            "type": "tool",
            "id": "call_1",
            "name": "read",
            "state": {"status": "completed", "input": {}},
        }
        handler = Handler(
            messages=[
                {
                    "id": "msg_u",
                    "type": "user",
                    "payload": {"text": "Add greet.txt"},
                },
                {
                    "id": "msg_tool",
                    "type": "assistant",
                    "content": [tool_part],
                    "finish": "tool-calls",
                    "time": {"created": 1},
                },
                _assistant(2, "Done."),
                _idle(3),
            ]
        )
        runtime = _runtime(handler)
        request = _request()
        request.session_id = "ses_test"
        events: list[Any] = []
        result = runtime.run(request, on_event=events.append)
        assert result.ok is True
        assert result.text == "Done."
        assert result.tool_calls == [
            {"tool": "read", "status": "completed", "call_id": "call_1"}
        ]
        assert result.usage == {"input": 10, "output": 2}
        assert result.external_session_id == "ses_test"
        prompt_call = next(c for c in handler.calls if c.url.path.endswith("/prompt"))
        assert json.loads(prompt_call.content) == {
            "text": "You are the Implementer inside OpenUltron.\n\nAdd greet.txt"
        }
        assert any(
            c.url.path == "/api/experimental/session/ses_test/wait"
            for c in handler.calls
        )
        assert [event.kind for event in events] == ["started", "text"]

    def test_run_without_session_creates_one(self) -> None:
        handler = Handler()
        runtime = _runtime(handler)
        request = _request()
        result = runtime.run(request)
        assert result.ok is True
        paths = [c.url.path for c in handler.calls]
        assert paths[0] == "/api/session"
        assert paths[1] == "/api/session/ses_test/prompt"

    def test_prompt_http_error_is_reported(self) -> None:
        handler = Handler()
        handler.prompt_status = 500
        request = _request()
        request.session_id = "ses_test"
        result = _runtime(handler).run(request)
        assert result.ok is False
        assert "500" in result.error
        assert not any("/message" in c.url.path for c in handler.calls)

    @pytest.mark.parametrize("status", [404, 500, 503])
    def test_wait_http_error_is_reported(self, status: int) -> None:
        handler = Handler()
        handler.wait_status = status
        request = _request()
        request.session_id = "ses_test"
        result = _runtime(handler).run(request)
        assert result.ok is False
        assert str(status) in result.error
        assert not any("/message" in c.url.path for c in handler.calls)

    def test_wait_timeout_cancels_and_is_an_error(self) -> None:
        handler = Handler()
        handler.wait_status = httpx.ReadTimeout("slow turn")
        request = _request()
        request.session_id = "ses_test"
        result = _runtime(handler).run(request)
        assert result.ok is False
        assert "did not answer" in result.error
        assert handler.interrupted == 1

    @pytest.mark.parametrize(
        "messages,needle",
        [
            ([_idle(2)], "without an assistant reply"),
            ([_assistant(2)], "incomplete turn"),
            (
                [_assistant(2), _idle(3, outcome="failed", error={"message": "boom"})],
                "boom",
            ),
            (
                [_assistant(2, finish="error"), _idle(3)],
                "assistant failed",
            ),
            (
                [
                    _assistant(
                        2,
                        "Partial",
                        error={"message": "rate limited"},
                    ),
                    _idle(3),
                ],
                "rate limited",
            ),
            ([_assistant(2, finish="unknown"), _idle(3)], "unfinished"),
            ([_assistant(2, text=""), _idle(3)], "without assistant text"),
            (
                [_assistant(2), _idle(3), _assistant(4, "Partial")],
                "incomplete turn",
            ),
        ],
    )
    def test_failed_or_incomplete_turn_is_never_success(
        self, messages: list[dict], needle: str
    ) -> None:
        handler = Handler(messages)
        request = _request()
        request.session_id = "ses_test"
        result = _runtime(handler).run(request)
        assert result.ok is False
        assert needle in result.error

    def test_free_limit_error_carries_the_provider_retry_delay(self) -> None:
        error = {
            "type": "provider.free-limit",
            "message": "Free usage limit reached",
            "retryAfterMs": 120000,
        }
        handler = Handler(
            [
                _assistant(2, text="", finish="error", error=error),
                _idle(3, outcome="failed", error=error),
            ]
        )
        request = _request()
        request.session_id = "ses_test"
        result = _runtime(handler).run(request)
        assert result.ok is False
        assert "Free usage limit reached" in result.error
        assert result.retry_after_seconds == 120.0
        assert result.to_dict()["retry_after_seconds"] == 120.0

    def test_transcript_http_error_is_reported(self) -> None:
        handler = Handler()
        handler.transcript_status = 500
        request = _request()
        request.session_id = "ses_test"
        result = _runtime(handler).run(request)
        assert result.ok is False
        assert "transcript" in result.error

    def test_cancel_calls_interrupt(self) -> None:
        handler = Handler()
        runtime = _runtime(handler)
        assert runtime.cancel("ses_test") is True
        assert handler.interrupted == 1
        interrupt = next(c for c in handler.calls if c.url.path.endswith("/interrupt"))
        assert interrupt.method == "POST"
        assert runtime.cancel("") is False


class TestPagination:
    def test_reads_every_page_and_passes_the_cursor(self) -> None:
        pages = {
            None: {
                "data": [_assistant(2, "First")],
                "cursor": {"next": "asc:2"},
            },
            "asc:2": {
                "data": [_assistant(3, "Final answer."), _idle(4)],
                "cursor": {"next": None},
            },
        }
        seen_params: list[dict[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.headers.get("authorization") != _auth():
                return httpx.Response(401)
            if request.url.path == "/api/session/ses_test/message":
                params = dict(request.url.params)
                seen_params.append(params)
                return httpx.Response(200, json=pages[params.get("cursor")])
            if request.url.path == "/api/session/ses_test/prompt":
                return httpx.Response(200, json={})
            if request.url.path.endswith("/wait"):
                return httpx.Response(204)
            return httpx.Response(404)

        runtime = OpenCodeRuntime(
            "http://opencode.invalid",
            password=PASSWORD,
            transport=httpx.MockTransport(handler),
        )
        request = _request()
        request.session_id = "ses_test"
        result = runtime.run(request)
        assert result.ok is True
        assert result.text == "Final answer."
        assert seen_params[0]["order"] == "asc"
        assert "cursor" not in seen_params[0]
        assert seen_params[1]["cursor"] == "asc:2"
        assert "order" not in seen_params[1]

    def test_repeated_cursor_is_an_error_not_a_loop(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/session/ses_test/message":
                return httpx.Response(
                    200,
                    json={
                        "data": [_assistant(2, "Partial")],
                        "cursor": {"next": "asc:1"},
                    },
                )
            if request.url.path == "/api/session/ses_test/prompt":
                return httpx.Response(200, json={})
            if request.url.path.endswith("/wait"):
                return httpx.Response(204)
            return httpx.Response(404)

        runtime = OpenCodeRuntime(
            "http://opencode.invalid",
            password=PASSWORD,
            transport=httpx.MockTransport(handler),
        )
        request = _request()
        request.session_id = "ses_test"
        result = runtime.run(request)
        assert result.ok is False
        assert "repeated" in result.error


class TestCancellation:
    def test_pre_cancelled_token_does_not_post_a_prompt(self) -> None:
        handler = Handler()
        request = _request()
        request.session_id = "ses_test"
        token = CancellationToken()
        token.cancel()
        result = _runtime(handler).run(request, token=token)
        assert result.ok is False
        assert "cancelled" in result.error
        assert not any(c.url.path.endswith("/prompt") for c in handler.calls)

    def test_cancel_during_wait_interrupts_the_session(self) -> None:
        handler = Handler()
        handler.wait_release = threading.Event()
        runtime = _runtime(handler)
        request = _request()
        request.session_id = "ses_test"
        token = CancellationToken()
        outcome: dict[str, Any] = {}

        def call() -> None:
            outcome["result"] = runtime.run(request, token=token)

        worker = threading.Thread(target=call, daemon=True)
        worker.start()
        assert handler.wait_entered.wait(timeout=3)
        token.cancel()
        handler.wait_release.set()
        worker.join(timeout=5)
        assert not worker.is_alive()
        result = outcome["result"]
        assert result.ok is False
        assert result.error == "cancelled"
        assert handler.interrupted == 1


class TestDiscoveryAndPasswords:
    def test_password_order_and_service_file(self, tmp_path, monkeypatch) -> None:
        service = tmp_path / "service.json"
        service.write_text(json.dumps({"password": "file-password"}), encoding="utf-8")
        monkeypatch.setenv("OPENCODE_SERVICE_FILE", str(service))
        monkeypatch.delenv("OPENCODE_PASSWORD", raising=False)
        monkeypatch.delenv("OPENCODE_SERVER_PASSWORD", raising=False)
        assert resolve_opencode_password() == "file-password"
        assert resolve_opencode_password("explicit") == "explicit"
        monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", "legacy-env")
        assert resolve_opencode_password() == "legacy-env"
        monkeypatch.setenv("OPENCODE_PASSWORD", "modern-env")
        assert resolve_opencode_password() == "modern-env"
        assert resolve_opencode_password("explicit") == "explicit"

    def test_find_cli_falls_back_to_the_desktop_bundle(
        self, tmp_path, monkeypatch
    ) -> None:
        monkeypatch.setattr(
            "ultron.orchestrator.runtime.shutil.which", lambda name: None
        )
        appdata = tmp_path / "appdata"
        local = tmp_path / "local"
        monkeypatch.setenv("APPDATA", str(appdata))
        monkeypatch.setenv("LOCALAPPDATA", str(local))
        assert find_opencode_cli() is None
        exe_name = "opencode-cli.exe" if os.name == "nt" else "opencode-cli"
        bundled = appdata / "ai.opencode.desktop" / "cli" / "2.5.1-x64" / exe_name
        bundled.parent.mkdir(parents=True)
        bundled.write_text("", encoding="utf-8")
        assert find_opencode_cli() == str(bundled)
        assert find_opencode_cli("missing-cli-name") is None

    def test_discover_service_reads_cli_status_url(
        self, tmp_path, monkeypatch
    ) -> None:
        service = tmp_path / "service.json"
        service.write_text(json.dumps({"password": "file-password"}), encoding="utf-8")
        monkeypatch.setenv("OPENCODE_SERVICE_FILE", str(service))
        monkeypatch.delenv("OPENCODE_PASSWORD", raising=False)
        monkeypatch.delenv("OPENCODE_SERVER_PASSWORD", raising=False)
        monkeypatch.setattr(
            "ultron.orchestrator.runtime.find_opencode_cli",
            lambda command="": "/fake/opencode-cli",
        )
        seen: list[list[str]] = []

        def fake_run(argv, **kwargs):
            seen.append(list(argv))
            return SimpleNamespace(
                stdout="\x1b[32mhttp://127.0.0.1:5555/\x1b[0m\n", stderr=""
            )

        monkeypatch.setattr("ultron.orchestrator.runtime.subprocess.run", fake_run)
        assert discover_opencode_service() == (
            "http://127.0.0.1:5555",
            "file-password",
        )
        assert seen == [["/fake/opencode-cli", "service", "status"]]

        monkeypatch.setattr(
            "ultron.orchestrator.runtime.subprocess.run",
            lambda argv, **kwargs: SimpleNamespace(stdout="not running\n", stderr=""),
        )
        assert discover_opencode_service() == ("", "file-password")

    def test_empty_url_discovers_the_service_and_its_password(
        self, monkeypatch
    ) -> None:
        handler = Handler()
        monkeypatch.delenv("OPENCODE_PASSWORD", raising=False)
        monkeypatch.delenv("OPENCODE_SERVER_PASSWORD", raising=False)
        monkeypatch.setattr(
            "ultron.orchestrator.runtime.discover_opencode_service",
            lambda command="": ("http://opencode.invalid", PASSWORD),
        )
        runtime = OpenCodeRuntime(
            "",
            password="",
            transport=httpx.MockTransport(handler),
        )
        assert runtime.health()["healthy"] is True
        assert runtime.active_base_url == "http://opencode.invalid"
        assert handler.calls[0].headers["authorization"] == _auth()

    def test_missing_service_is_a_clear_unavailable_error(
        self, monkeypatch
    ) -> None:
        monkeypatch.delenv("OPENCODE_PASSWORD", raising=False)
        monkeypatch.delenv("OPENCODE_SERVER_PASSWORD", raising=False)
        monkeypatch.setattr(
            "ultron.orchestrator.runtime.discover_opencode_service",
            lambda command="": ("", ""),
        )
        runtime = OpenCodeRuntime("", password="")
        assert runtime.available() is False
        with pytest.raises(RuntimeUnavailable, match="no running OpenCode service"):
            runtime.health()


class TestManagedServer:
    @pytest.mark.parametrize("evidence_only", [False, True])
    def test_server_start_passes_password_and_checks_v2_info(
        self, monkeypatch, evidence_only
    ) -> None:
        seen: dict[str, Any] = {}
        checked: dict[str, Any] = {}

        class FakeProcess:
            def poll(self):
                return None

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return 0

            def kill(self):
                pass

        def fake_popen(argv, **kwargs):
            seen["argv"] = argv
            seen["env"] = kwargs["env"]
            return FakeProcess()

        def fake_get(url, headers=None, timeout=None):
            checked["url"] = url
            checked["headers"] = headers
            return SimpleNamespace(status_code=200)

        monkeypatch.setattr(
            "ultron.orchestrator.runtime.find_opencode_cli",
            lambda command="": "/fake/opencode-cli",
        )
        monkeypatch.setattr(
            "ultron.orchestrator.runtime.subprocess.Popen", fake_popen
        )
        monkeypatch.setattr("ultron.orchestrator.runtime.httpx.get", fake_get)
        monkeypatch.delenv("OPENCODE_CONFIG_CONTENT", raising=False)
        server = OpenCodeServer(start_timeout=2.0, evidence_only=evidence_only)
        try:
            base_url = server.start()
        finally:
            server.stop()
        assert base_url == f"http://127.0.0.1:{server.port}"
        assert seen["argv"][:2] == ["/fake/opencode-cli", "serve"]
        if evidence_only:
            assert json.loads(seen["env"]["OPENCODE_CONFIG_CONTENT"]) == {
                "permissions": [
                    {"action": "*", "resource": "*", "effect": "deny"},
                    {"action": "read", "resource": "evidence.txt", "effect": "allow"},
                ]
            }
        else:
            assert "OPENCODE_CONFIG_CONTENT" not in seen["env"]
        assert seen["env"]["OPENCODE_PASSWORD"] == server.password
        assert seen["env"]["OPENCODE_SERVER_PASSWORD"] == server.password
        assert checked["url"].endswith("/api/info")
        assert checked["headers"]["Authorization"].startswith("Basic ")
        assert server.password not in checked["url"]


class TestConfig:
    def test_default_url_is_auto_discovered_and_env_can_pin_it(self) -> None:
        default = OrchestratorConfig.from_env({})
        assert default.runtime == "none"
        assert default.opencode_base_url == ""
        pinned = OrchestratorConfig.from_env(
            {
                "ULTRON_ORCHESTRATOR_RUNTIME": "opencode",
                "ULTRON_OPENCODE_URL": "http://127.0.0.1:9999/",
            }
        )
        assert pinned.opencode_base_url == "http://127.0.0.1:9999"
        with pytest.raises(ConfigError):
            OrchestratorConfig.from_env({"ULTRON_OPENCODE_URL": "127.0.0.1:9999"})

    def test_health_uses_utf8_http_response_without_side_effects(self) -> None:
        # A tiny read-only check that the JSON decoder sees the real payload.
        runtime = _runtime(Handler())
        payload = io.StringIO(json.dumps(runtime.health()))
        assert json.load(payload)["version"] == "2.5.1"
