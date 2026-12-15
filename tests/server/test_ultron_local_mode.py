"""Local-first routing, restricted tools and memory tests for the Ultron brain."""

from __future__ import annotations

import json
import pathlib

import httpx
import pytest

from ultron.server import (
    assistant_tools,
    ultron_brain,
    ultron_policy,
    ultron_provider,
    ultron_safety,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in (
        "ULTRON_PROVIDER",
        "ULTRON_PRIVACY",
        "ULTRON_TOOLS_ALLOWED",
        "ULTRON_TOOLS_DENIED",
        "ULTRON_TOOL_POLICY",
        "ULTRON_LOCAL_MODEL",
        "OMNIROUTE_LOCAL_FALLBACK",
        "OLLAMA_HOST",
    ):
        monkeypatch.delenv(name, raising=False)
    ultron_provider._HEALTH.update(at=0.0, ok=False)
    yield


class _Response:
    status_code = 200

    def __init__(self, message: dict):
        self._message = message

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return {"message": self._message}


class _Stream:
    status_code = 200

    def __init__(self, lines: list[dict]):
        self._lines = lines

    def __enter__(self) -> "_Stream":
        return self

    def __exit__(self, *exc) -> bool:
        return False

    def raise_for_status(self) -> None:
        return None

    def iter_lines(self):
        return iter(json.dumps(line) for line in self._lines)


def test_default_provider_is_local(monkeypatch):
    assert ultron_provider.provider() == "local"
    monkeypatch.setenv("ULTRON_PROVIDER", "cloud")
    assert ultron_provider.provider() == "cloud"
    monkeypatch.setenv("ULTRON_PROVIDER", "auto")
    assert ultron_provider.provider() == "auto"
    monkeypatch.setenv("ULTRON_PROVIDER", "nonsense")
    assert ultron_provider.provider() == "local"


def test_local_chat_uses_ollama_only(monkeypatch):
    calls: list[str] = []

    def fake_post(url, json=None, timeout=None):
        calls.append(url)
        return _Response({"role": "assistant", "content": "hello"})

    monkeypatch.setattr(httpx, "post", fake_post)
    out = ultron_brain._chat([{"role": "user", "content": "hi"}], tools=False)
    assert out["content"] == "hello"
    assert calls == [f"{ultron_provider.local_url()}/api/chat"]
    assert all("20128" not in url for url in calls)


def test_engine_discovery_skips_the_cloud_gateway(monkeypatch):
    from ultron.engine import _discovery

    monkeypatch.delenv("ULTRON_PROVIDER", raising=False)
    assert _discovery._cloud_probe_allowed() is False
    assert "omniroute" in _discovery._CLOUD_ENGINES
    monkeypatch.setenv("ULTRON_PROVIDER", "cloud")
    assert _discovery._cloud_probe_allowed() is True


def test_engine_discovery_does_not_probe_cloud_engines(monkeypatch):
    from ultron.core.config import load_config
    from ultron.core.registry import EngineRegistry
    from ultron.engine import discover_engines

    probed: list[str] = []

    class FakeCloudEngine:
        engine_id = "fake-cloud"
        is_cloud = True

        def health(self) -> bool:
            probed.append("fake-cloud")
            return True

    class FakeGatewayEngine:
        # OmniRoute has no is_cloud flag, so the registry key must skip it.
        engine_id = "omniroute"

        def health(self) -> bool:
            probed.append("omniroute")
            return True

    EngineRegistry.register_value("fake-cloud", FakeCloudEngine)
    EngineRegistry.register_value("omniroute", FakeGatewayEngine)

    monkeypatch.delenv("ULTRON_PROVIDER", raising=False)
    names = [key for key, _ in discover_engines(load_config())]
    assert probed == []
    assert "fake-cloud" not in names
    assert "omniroute" not in names

    # Positive control: with cloud requested, the same engines are probed.
    monkeypatch.setenv("ULTRON_PROVIDER", "cloud")
    names = [key for key, _ in discover_engines(load_config())]
    assert "fake-cloud" in names
    assert "omniroute" in names
    assert sorted(probed) == ["fake-cloud", "omniroute"]


def test_get_engine_can_keep_the_fallback_local():
    from ultron.core.config import UltronConfig
    from ultron.core.registry import EngineRegistry
    from ultron.engine import get_engine

    probed: list[str] = []

    class DownLocal:
        is_cloud = False

        def health(self) -> bool:
            return False

    class UpCloud:
        is_cloud = True

        def health(self) -> bool:
            probed.append("cloud")
            return True

    EngineRegistry.register_value("down-local", DownLocal)
    EngineRegistry.register_value("up-cloud", UpCloud)
    cfg = UltronConfig()
    cfg.engine.default = "down-local"

    assert get_engine(cfg, allow_cloud_fallback=False) is None
    assert probed == []

    # Positive control: the framework default still crosses the boundary.
    chosen = get_engine(cfg)
    assert chosen is not None
    assert chosen[0] == "up-cloud"


def test_hud_has_no_direct_cloud_or_framework_chat_route():
    root = pathlib.Path(__file__).resolve().parents[2]
    source = (root / "frontend" / "src" / "pages" / "UltronPage.tsx").read_text(
        encoding="utf-8"
    )
    assert "/omni" not in source
    assert "/v1/chat/completions" not in source


def test_local_mode_never_probes_the_gateway(monkeypatch):
    def no_get(*args, **kwargs):
        raise AssertionError("cloud gateway probed in local mode")

    monkeypatch.setattr(httpx, "get", no_get)
    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, json=None, timeout=None: _Response(
            {"role": "assistant", "content": "local"}
        ),
    )
    out = ultron_brain._chat([{"role": "user", "content": "hi"}], tools=False)
    assert out["content"] == "local"


def test_cloud_mode_without_gateway_fails_safe(monkeypatch):
    monkeypatch.setenv("ULTRON_PROVIDER", "cloud")
    monkeypatch.setattr(ultron_provider, "cloud_reachable", lambda: False)
    posts: list[str] = []
    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, json=None, timeout=None: posts.append(url)
        or _Response({"role": "assistant", "content": "local"}),
    )
    out = ultron_brain._chat([{"role": "user", "content": "hi"}], tools=False)
    assert "Cloud mode is on" in out["content"]
    assert "ULTRON_PROVIDER=local" in out["content"]
    assert posts == []  # no gateway request and no local fallback


def test_cloud_mode_stream_fails_safe(monkeypatch):
    monkeypatch.setenv("ULTRON_PROVIDER", "cloud")
    monkeypatch.setattr(ultron_provider, "cloud_reachable", lambda: False)
    posts: list[str] = []
    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, json=None, timeout=None: posts.append(url)
        or _Response({"role": "assistant", "content": "local"}),
    )

    def no_stream(*args, **kwargs):
        raise AssertionError("stream opened in cloud mode without a gateway")

    monkeypatch.setattr(httpx, "stream", no_stream)
    text = "".join(ultron_brain._chat_stream([{"role": "user", "content": "hi"}]))
    assert "Cloud mode is on" in text
    assert posts == []


def test_cloud_gateway_error_does_not_fall_back(monkeypatch):
    monkeypatch.setenv("ULTRON_PROVIDER", "cloud")
    monkeypatch.setattr(ultron_provider, "cloud_reachable", lambda: True)
    seen: list[str] = []

    def failing_post(url, json=None, timeout=None):
        seen.append(url)
        request = httpx.Request("POST", url)

        class _Bad:
            status_code = 502

            def raise_for_status(self):
                raise httpx.HTTPStatusError(
                    "bad gateway",
                    request=request,
                    response=httpx.Response(502, request=request),
                )

        return _Bad()

    monkeypatch.setattr(httpx, "post", failing_post)
    out = ultron_brain._chat([{"role": "user", "content": "hi"}], tools=False)
    assert "answered with an error" in out["content"]
    assert "ULTRON_PROVIDER=local" in out["content"]
    assert all("/api/chat" not in url for url in seen)


class _CloudResponse:
    status_code = 200

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return {
            "choices": [
                {"message": {"role": "assistant", "content": "cloud answer"}}
            ]
        }


def test_cloud_provider_is_opt_in(monkeypatch):
    calls: list[str] = []

    def fake_post(url, json=None, timeout=None):
        calls.append(url)
        return _CloudResponse()

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setenv("ULTRON_PROVIDER", "cloud")
    monkeypatch.setattr(ultron_provider, "cloud_reachable", lambda: True)
    out = ultron_brain._chat([{"role": "user", "content": "hi"}], tools=False)
    assert out["content"] == "cloud answer"
    assert calls and "20128" in calls[0]


def test_restricted_tools_hide_risky_groups(monkeypatch):
    names = {t["function"]["name"] for t in ultron_brain._tools()}
    assert {"remember", "recall", "system_status"} <= names
    for blocked in (
        "check_email",
        "draft_email",
        "web_search",
        "get_weather",
        "browser_open",
        "desktop_click",
        "read_clipboard",
        "read_screen",
        "find_files",
        "open_file",
        "move_file",
        "create_file",
        "power",
        "bugbounty_scope",
        "calendar_events",
    ):
        assert blocked not in names, blocked
    assert ultron_policy.allowed_groups() == {
        "local_device",
        "memory",
        "reminders",
        "system",
    }


def test_tool_group_can_be_enabled(monkeypatch):
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "email")
    names = {t["function"]["name"] for t in ultron_brain._tools()}
    assert {"check_email", "draft_email"} <= names
    assert "browser_open" not in names


def test_files_group_creates_a_text_file(tmp_path, monkeypatch):
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    monkeypatch.setattr(assistant_tools, "_HOME", tmp_path)
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "files")
    names = {t["function"]["name"] for t in ultron_brain._tools()}
    assert {"create_file", "find_files", "open_file", "move_file"} <= names
    assert ultron_policy.allowed("create_file") is True
    said = (
        "create a new text document in my downloads folder that has one word "
        "from each letter of the alphabet. name this file test.txt, and report "
        "back to me when you are finished."
    )
    out = assistant_tools.run(
        "create_file",
        {
            "folder": "Downloads",
            "name": "test.txt",
            "content": "apple\nbat\ncylinder\n",
        },
        said,
    )
    assert "Created Downloads/test.txt" in out
    target = downloads / "test.txt"
    assert target.read_text(encoding="utf-8") == "apple\nbat\ncylinder\n"
    again = assistant_tools.run(
        "create_file",
        {"folder": "Downloads", "name": "test.txt", "content": "replace"},
        said,
    )
    assert "already exists" in again
    assert target.read_text(encoding="utf-8") == "apple\nbat\ncylinder\n"


def test_create_file_gates_and_path_rules(tmp_path, monkeypatch):
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    monkeypatch.setattr(assistant_tools, "_HOME", tmp_path)
    out = assistant_tools.run(
        "create_file",
        {"folder": "Downloads", "name": "notes.txt", "content": "x"},
        "what is the weather",
    )
    assert out.startswith("Only create files")
    assert not (downloads / "notes.txt").exists()
    said = "create a file notes.txt in my downloads folder"
    rejected = [
        {"folder": "Downloads", "name": "../escape.txt", "content": "x"},
        {"folder": "Other", "name": "notes.txt", "content": "x"},
        {"folder": "Downloads", "name": "run.sh", "content": "echo hi"},
        {"folder": "Downloads", "name": "run.bat", "content": "echo hi"},
        {"folder": "Downloads", "name": "page.html", "content": "<p>x</p>"},
        {"folder": "Downloads", "name": ".env", "content": "SECRET=1"},
        {"folder": "Downloads", "name": "README", "content": "x"},
        {"path": "C:/Users/YourUsername/Downloads/notes.txt", "content": "x"},
        {"folder": "Downloads", "name": "notes.txt"},
    ]
    for args in rejected:
        result = assistant_tools.run("create_file", args, said)
        assert "Created" not in result, (args, result)
    assert not (tmp_path / "escape.txt").exists()
    assert not list(downloads.iterdir())
    ok = assistant_tools.run(
        "create_file",
        {"folder": "Downloads", "name": "notes.txt", "content": "hello"},
        "notes.txt in Downloads, please create it.",
    )
    assert "Created Downloads/notes.txt" in ok
    assert (downloads / "notes.txt").read_text(encoding="utf-8") == "hello"


def test_open_level_allows_everything(monkeypatch):
    monkeypatch.setenv("ULTRON_PRIVACY", "open")
    names = {t["function"]["name"] for t in ultron_brain._tools()}
    assert {"browser_open", "desktop_click", "bugbounty_scope", "check_email"} <= names


def test_disabled_tool_refusal_appends_enable_hint(monkeypatch):
    call = {
        "message": {"content": '{"name": "check_email", "arguments": {}}'},
        "done": True,
    }
    monkeypatch.setattr(
        httpx, "stream", lambda method, url, json=None, timeout=None: _Stream([call])
    )
    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, json=None, timeout=None: _Response(
            {"role": "assistant", "content": "Email is off."}
        ),
    )
    text, _ = ultron_brain.reply(
        "hint", [{"role": "user", "content": "check my email"}]
    )
    assert "Email is off." in text
    assert "ULTRON_TOOLS_ALLOWED=email" in text
    assert "hint" not in ultron_brain._DISABLED


def test_refusal_hint_names_the_enable_switch():
    hints = ultron_policy.refusal_hint(
        [{"role": "user", "content": "Check my email inbox."}],
        "I'm sorry, but I don't have access to your email inbox.",
    )
    assert "ULTRON_TOOLS_ALLOWED=email" in hints
    # A normal answer about email is not a refusal, so no hint is attached.
    assert (
        ultron_policy.refusal_hint(
            [{"role": "user", "content": "Check my email inbox."}],
            "Your inbox has three messages.",
        )
        == ""
    )


def test_disabled_tool_is_refused():
    out = ultron_brain._run_tool_raw("t", "check_email", {}, "check my email")
    assert out.startswith("The tool check_email is turned off")


def test_text_json_tool_call_is_parsed_and_hidden(monkeypatch):
    call = {"message": {"content": '{"name": "recall", "arguments": {}}'}, "done": True}
    ran: list[str] = []

    def fake_stream(method, url, json=None, timeout=None):
        assert url.endswith("/api/chat"), url
        return _Stream([call])

    def fake_post(url, json=None, timeout=None):
        return _Response({"role": "assistant", "content": "You have one note."})

    def fake_run_tool(conv, name, args, said=""):
        ran.append(name)
        return "[]"

    monkeypatch.setattr(httpx, "stream", fake_stream)
    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(ultron_brain, "_run_tool", fake_run_tool)
    text = "".join(
        ultron_brain.reply_stream(
            "t", [{"role": "user", "content": "What do you remember?"}]
        )
    )
    assert "{" not in text and "recall" not in text
    assert ran == ["recall"]  # the repeated loop is stopped after one call
    assert text.strip() == "You have one note."


def test_json_tool_call_parser_accepts_empty_arguments():
    calls = ultron_brain._text_tool_calls('{"name": "recall", "arguments": {}}')
    assert calls[0]["function"]["name"] == "recall"
    assert json.loads(calls[0]["function"]["arguments"]) == {}
    assert ultron_brain._strip_tool_text('{"name": "recall", "arguments": {}}') == ""


def test_ollama_messages_keep_tool_results_and_calls():
    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "recall", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "tool_name": "recall", "content": "[]"},
    ]
    converted = ultron_provider.to_ollama_messages(messages)
    assert converted[0]["tool_calls"][0]["function"]["arguments"] == {}
    assert converted[1]["tool_name"] == "recall"


def test_every_brain_tool_is_in_a_policy_group():
    names = {t["function"]["name"] for t in ultron_brain.TOOLS}
    for module in ultron_brain._modules():
        names |= {t["function"]["name"] for t in module.TOOLS}
    assert names <= set(ultron_policy.TOOL_GROUP)
    assert ultron_policy.TOOL_GROUP["create_file"] == "files"


def test_status_does_not_touch_cloud_in_local_mode(monkeypatch):
    def boom():
        raise AssertionError("cloud probe must not run in local mode")

    monkeypatch.setattr(ultron_provider, "cloud_reachable", boom)
    status = ultron_policy.status()
    assert status["provider"] == "local"
    assert status["cloud_reachable"] is None


def test_memory_persists_across_connections(tmp_path, monkeypatch):
    monkeypatch.setattr(ultron_safety, "DB_PATH", tmp_path / "ultron.db")
    result = assistant_tools.run(
        "remember", {"fact": "I live in Pune"}, "remember I live in Pune"
    )
    assert result == "Remembered: I live in Pune"
    # A fresh connection is what a restart gives the next process.
    assert assistant_tools.memory_facts() == ["I live in Pune"]
    assert (tmp_path / "ultron.db").exists()
