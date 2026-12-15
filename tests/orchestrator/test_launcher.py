"""Unit tests for the launcher helpers. No processes or browser are started."""

from __future__ import annotations

import json
import logging
import os

import pytest

from ultron import launcher
from ultron.orchestrator import runtime as opencode_runtime


def _log() -> logging.Logger:
    return logging.getLogger("test-launcher")


def _fake_api_root(tmp_path):
    root = tmp_path / "repo"
    exe = root / ".venv" / (
        "Scripts/python.exe" if os.name == "nt" else "bin/python"
    )
    exe.parent.mkdir(parents=True)
    exe.write_text("", encoding="utf-8")
    return root


def _ready_api_status(config: dict | None = None) -> dict:
    return {
        "started": True,
        "runtime": "opencode",
        "models": [{"model": "free-model"}],
        "config": config or {},
        "lanes": {},
    }


def test_default_home_uses_ultron_home(tmp_path, monkeypatch) -> None:
    target = tmp_path / "custom-home"
    monkeypatch.setenv("ULTRON_HOME", str(target))
    assert launcher._default_home() == target


def test_load_env_file_sets_defaults_and_keeps_quoted_commands(
    tmp_path, monkeypatch
) -> None:
    env_file = tmp_path / "orchestrator.env"
    env_file.write_text(
        "# local settings\n"
        "ULTRON_ORCHESTRATOR_RUNTIME=opencode\n"
        'ULTRON_PROJECT_CHECKS="C:\\venv\\python.exe" -m pytest -q\n'
        "ULTRON_QUOTED='value'\n"
        "ULTRON_EXPANDED=%TEST_EXPAND_DIR%/data\n"
        "not a setting\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TEST_EXPAND_DIR", "C:/work")
    monkeypatch.delenv("ULTRON_ORCHESTRATOR_RUNTIME", raising=False)
    monkeypatch.delenv("ULTRON_PROJECT_CHECKS", raising=False)
    monkeypatch.delenv("ULTRON_QUOTED", raising=False)
    monkeypatch.delenv("ULTRON_EXPANDED", raising=False)
    launcher.load_env_file(env_file)
    assert os.environ["ULTRON_ORCHESTRATOR_RUNTIME"] == "opencode"
    assert (
        os.environ["ULTRON_PROJECT_CHECKS"]
        == '"C:\\venv\\python.exe" -m pytest -q'
    )
    assert os.environ["ULTRON_QUOTED"] == "value"
    assert os.environ["ULTRON_EXPANDED"] == "C:/work/data"
    monkeypatch.setenv("ULTRON_ORCHESTRATOR_RUNTIME", "custom")
    launcher.load_env_file(env_file)
    assert os.environ["ULTRON_ORCHESTRATOR_RUNTIME"] == "custom"


def test_orchestrator_env_example_project_root_expands(
    tmp_path, monkeypatch
) -> None:
    example = (
        launcher.ROOT
        / "configs"
        / "ultron"
        / "examples"
        / "orchestrator.env.example"
    )
    line = next(
        item
        for item in example.read_text(encoding="utf-8").splitlines()
        if item.startswith("ULTRON_PROJECT_ROOT=")
    )
    env_file = tmp_path / "one-line.env"
    env_file.write_text(line + "\n", encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", r"C:\Users\test")
    monkeypatch.delenv("ULTRON_PROJECT_ROOT", raising=False)
    launcher.load_env_file(env_file)
    assert os.environ["ULTRON_PROJECT_ROOT"] == r"C:\Users\test\Documents\AI"


def test_server_busy_only_counts_running_jobs() -> None:
    queued = {"lanes": {"review": {"queued": 2, "running": 0}}}
    running = {"lanes": {"implementation": {"queued": 0, "running": 1}}}
    assert launcher._server_busy(queued) is False
    assert launcher._server_busy(running) is True
    assert launcher._server_busy({}) is False


def test_seed_models_file_copies_the_real_example_once(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(launcher, "HOME_DIR", home)
    launcher._seed_models_file(_log())
    target = home / "orchestrator-models.json"
    example = (
        launcher.ROOT
        / "configs"
        / "ultron"
        / "examples"
        / "orchestrator-models.example.json"
    )
    assert target.read_text(encoding="utf-8") == example.read_text(encoding="utf-8")
    data = json.loads(target.read_text(encoding="utf-8"))
    assert len(data["models"]) == 10
    assert all(
        item["provider"] == "opencode" and item["cost_class"] == "free"
        for item in data["models"]
    )
    target.write_text('{"models": [1]}\n', encoding="utf-8")
    launcher._seed_models_file(_log())
    assert target.read_text(encoding="utf-8") == '{"models": [1]}\n'


def test_ensure_opencode_reuses_a_running_service(monkeypatch) -> None:
    monkeypatch.delenv("ULTRON_OPENCODE_START_SERVER", raising=False)
    monkeypatch.setattr(
        opencode_runtime,
        "discover_opencode_service",
        lambda: ("http://127.0.0.1:28894", "pw"),
    )
    monkeypatch.setattr(
        opencode_runtime,
        "find_opencode_cli",
        lambda: pytest.fail("CLI should not be needed"),
    )
    monkeypatch.setattr(
        launcher, "_opencode_ok", lambda url, password: url.endswith(":28894")
    )
    assert launcher._ensure_opencode(_log()) is True


def test_ensure_opencode_starts_the_background_service(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(launcher, "HOME_DIR", home)
    monkeypatch.delenv("ULTRON_OPENCODE_START_SERVER", raising=False)
    discoveries = iter([("", ""), ("http://127.0.0.1:28894", "secret")])
    monkeypatch.setattr(
        opencode_runtime, "discover_opencode_service", lambda: next(discoveries)
    )
    monkeypatch.setattr(
        opencode_runtime, "find_opencode_cli", lambda: "C:/fake/opencode-cli.exe"
    )
    monkeypatch.setattr(
        launcher,
        "_opencode_ok",
        lambda url, password: url.endswith(":28894") and password == "secret",
    )
    runs: list[tuple[list[str], dict]] = []

    def fake_run(cmd, **kwargs):
        runs.append((cmd, kwargs))
        return None

    monkeypatch.setattr(launcher.subprocess, "run", fake_run)
    assert launcher._ensure_opencode(_log()) is True
    assert len(runs) == 1
    assert runs[0][0] == ["C:/fake/opencode-cli.exe", "service", "start"]
    assert runs[0][1]["timeout"] == 30
    assert "ULTRON_OPENCODE_START_SERVER" not in os.environ


def test_ensure_opencode_falls_back_without_cli(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(launcher, "HOME_DIR", home)
    monkeypatch.delenv("ULTRON_OPENCODE_START_SERVER", raising=False)
    monkeypatch.setattr(opencode_runtime, "discover_opencode_service", lambda: ("", ""))
    monkeypatch.setattr(opencode_runtime, "find_opencode_cli", lambda: None)
    assert launcher._ensure_opencode(_log()) is False
    assert "ULTRON_OPENCODE_START_SERVER" not in os.environ


def test_ensure_opencode_respects_private_server_setting(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(launcher, "HOME_DIR", home)
    monkeypatch.setenv("ULTRON_OPENCODE_START_SERVER", "1")
    monkeypatch.setattr(
        opencode_runtime,
        "discover_opencode_service",
        lambda: pytest.fail("discovery should not run"),
    )
    assert launcher._ensure_opencode(_log()) is False


def test_ensure_api_reuses_a_ready_api(monkeypatch) -> None:
    expected = {"local_compact_context": True}
    ready = _ready_api_status(expected)
    monkeypatch.setattr(launcher, "_expected_api_config", lambda: expected)
    monkeypatch.setattr(launcher, "_api_status", lambda: ready)
    monkeypatch.setattr(
        launcher,
        "_port_open",
        lambda host, port: pytest.fail("port check should not run"),
    )
    assert launcher._ensure_api(_log()) is True


def test_ensure_api_does_not_restart_a_busy_api(monkeypatch) -> None:
    busy = {
        "started": True,
        "runtime": "none",
        "models": [],
        "config": {},
        "lanes": {"implementation": {"queued": 2, "running": 1}},
    }
    monkeypatch.setattr(launcher, "_expected_api_config", lambda: {})
    monkeypatch.setattr(launcher, "_api_status", lambda: busy)
    monkeypatch.setattr(
        launcher,
        "_stop_ultron_listener",
        lambda port, log: pytest.fail("busy API must not be stopped"),
    )
    assert launcher._ensure_api(_log()) is False


@pytest.mark.parametrize(
    ("per_workspace_servers", "expected_start_server"),
    [(True, "1"), (False, None)],
)
def test_ensure_api_starts_the_api_process(
    tmp_path, monkeypatch, per_workspace_servers, expected_start_server
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    root = _fake_api_root(tmp_path)
    monkeypatch.setattr(launcher, "HOME_DIR", home)
    monkeypatch.setattr(launcher, "ROOT", root)
    monkeypatch.delenv("ULTRON_OPENCODE_START_SERVER", raising=False)
    monkeypatch.setattr(launcher, "_expected_api_config", lambda: {})
    ready = _ready_api_status()
    statuses = iter([None, ready])
    monkeypatch.setattr(launcher, "_api_status", lambda: next(statuses))
    monkeypatch.setattr(launcher, "_port_open", lambda host, port: False)
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)
    started: list[tuple[list[str], dict]] = []

    def fake_popen(cmd, **kwargs):
        started.append((cmd, kwargs))
        return None

    monkeypatch.setattr(launcher.subprocess, "Popen", fake_popen)
    assert (
        launcher._ensure_api(
            _log(), per_workspace_servers=per_workspace_servers
        )
        is True
    )
    assert len(started) == 1
    cmd, kwargs = started[0]
    assert "ultron.server.orchestrator_app" in cmd
    assert "--host" in cmd and "--port" in cmd
    assert kwargs["env"]["ULTRON_ORCHESTRATOR_RUNTIME"] == "opencode"
    assert (
        kwargs["env"].get("ULTRON_OPENCODE_START_SERVER")
        == expected_start_server
    )


def test_ensure_api_restarts_an_idle_api_with_another_runtime(
    tmp_path, monkeypatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    root = _fake_api_root(tmp_path)
    monkeypatch.setattr(launcher, "HOME_DIR", home)
    monkeypatch.setattr(launcher, "ROOT", root)
    monkeypatch.delenv("ULTRON_OPENCODE_START_SERVER", raising=False)
    monkeypatch.setattr(launcher, "_expected_api_config", lambda: {})
    idle = {
        "started": True,
        "runtime": "none",
        "models": [],
        "config": {},
        "lanes": {},
    }
    ready = _ready_api_status()
    statuses = iter([idle, ready])
    monkeypatch.setattr(launcher, "_api_status", lambda: next(statuses))
    stopped: list[int] = []
    monkeypatch.setattr(
        launcher,
        "_stop_ultron_listener",
        lambda port, log: stopped.append(port) or True,
    )
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)
    started: list[list[str]] = []
    monkeypatch.setattr(
        launcher.subprocess,
        "Popen",
        lambda cmd, **kwargs: started.append(cmd) or None,
    )
    assert launcher._ensure_api(_log()) is True
    assert stopped == [launcher.API_PORT]
    assert len(started) == 1
    assert "ultron.server.orchestrator_app" in started[0]


def test_ensure_api_restarts_an_idle_api_with_changed_local_config(
    tmp_path, monkeypatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    root = _fake_api_root(tmp_path)
    monkeypatch.setattr(launcher, "HOME_DIR", home)
    monkeypatch.setattr(launcher, "ROOT", root)
    monkeypatch.delenv("ULTRON_OPENCODE_START_SERVER", raising=False)
    expected = {
        "local_compact_context": True,
        "local_model": "new-model",
    }
    stale = _ready_api_status(
        {"local_compact_context": False, "local_model": "old-model"}
    )
    ready = _ready_api_status(expected)
    monkeypatch.setattr(launcher, "_expected_api_config", lambda: expected)
    statuses = iter([stale, ready])
    monkeypatch.setattr(launcher, "_api_status", lambda: next(statuses))
    stopped: list[int] = []
    monkeypatch.setattr(
        launcher,
        "_stop_ultron_listener",
        lambda port, log: stopped.append(port) or True,
    )
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)
    started: list[list[str]] = []
    monkeypatch.setattr(
        launcher.subprocess,
        "Popen",
        lambda cmd, **kwargs: started.append(cmd) or None,
    )
    assert launcher._ensure_api(_log()) is True
    assert stopped == [launcher.API_PORT]
    assert len(started) == 1


def test_ensure_hud_reuses_a_running_hud(monkeypatch) -> None:
    monkeypatch.setattr(launcher, "_hud_ok", lambda: True)
    assert launcher._ensure_hud(_log()) is True


def test_ensure_hud_starts_vite(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    root = tmp_path / "repo"
    (root / "frontend" / "node_modules").mkdir(parents=True)
    monkeypatch.setattr(launcher, "HOME_DIR", home)
    monkeypatch.setattr(launcher, "ROOT", root)
    checks = iter([False, True])
    monkeypatch.setattr(launcher, "_hud_ok", lambda: next(checks))
    monkeypatch.setattr(launcher, "_port_open", lambda host, port: False)
    monkeypatch.setattr(
        launcher.shutil,
        "which",
        lambda name: "C:/node/npm.cmd" if name in {"npm.cmd", "npm"} else None,
    )
    started: list[tuple[list[str], dict]] = []

    def fake_popen(cmd, **kwargs):
        started.append((cmd, kwargs))
        return None

    monkeypatch.setattr(launcher.subprocess, "Popen", fake_popen)
    assert launcher._ensure_hud(_log()) is True
    assert len(started) == 1
    cmd, kwargs = started[0]
    assert cmd[:3] == ["C:/node/npm.cmd", "run", "dev"]
    assert kwargs["env"]["VITE_API_URL"] == ""
    assert (
        kwargs["env"]["OPENJARVIS_VITE_PROXY_TARGET"]
        == f"http://127.0.0.1:{launcher.API_PORT}"
    )


def test_main_passes_private_server_mode_to_the_api(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(launcher, "HOME_DIR", home)
    monkeypatch.setattr(launcher, "ROOT", tmp_path / "repo")
    monkeypatch.setattr(launcher, "_ensure_opencode", lambda log: False)
    monkeypatch.setattr(launcher, "_preflight_free_registry", lambda log: True)
    monkeypatch.setattr(launcher, "_ensure_magnitude", lambda log: True)
    monkeypatch.delenv("ULTRON_LOCAL_COMPACT_CONTEXT", raising=False)
    api_calls: list[bool] = []

    def fake_api(log, *, per_workspace_servers=False):
        api_calls.append(per_workspace_servers)
        return True

    monkeypatch.setattr(launcher, "_ensure_api", fake_api)
    monkeypatch.setattr(launcher, "_ensure_hud", lambda log: True)
    assert launcher.main([]) == 0
    assert api_calls == [True]
    assert os.environ["ULTRON_LOCAL_COMPACT_CONTEXT"] == "1"


def test_main_preserves_explicit_compact_context_zero(
    tmp_path, monkeypatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "orchestrator.env").write_text(
        "ULTRON_LOCAL_COMPACT_CONTEXT=0\n", encoding="utf-8"
    )
    monkeypatch.setattr(launcher, "HOME_DIR", home)
    monkeypatch.setattr(launcher, "ROOT", tmp_path / "repo")
    monkeypatch.setattr(launcher, "_ensure_opencode", lambda log: False)
    monkeypatch.setattr(launcher, "_preflight_free_registry", lambda log: True)
    monkeypatch.setattr(launcher, "_ensure_magnitude", lambda log: True)
    monkeypatch.delenv("ULTRON_LOCAL_COMPACT_CONTEXT", raising=False)
    monkeypatch.setattr(
        launcher,
        "_ensure_api",
        lambda log, *, per_workspace_servers=False: True,
    )
    monkeypatch.setattr(launcher, "_ensure_hud", lambda log: True)
    assert launcher.main([]) == 0
    assert os.environ["ULTRON_LOCAL_COMPACT_CONTEXT"] == "0"


def test_preflight_free_registry_rejects_paid_only(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(launcher, "HOME_DIR", home)
    paid = {"models": [{"provider": "openai", "model": "m", "cost_class": "paid"}]}
    (home / "orchestrator-models.json").write_text(
        json.dumps(paid),
        encoding="utf-8",
    )
    assert launcher._preflight_free_registry(_log()) is False
    free = {"models": [{"provider": "opencode", "model": "free", "cost_class": "free"}]}
    (home / "orchestrator-models.json").write_text(
        json.dumps(free),
        encoding="utf-8",
    )
    assert launcher._preflight_free_registry(_log()) is True


MODEL_ID = (
    "hf:nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-4GB/"
    "Nemotron-3.5-Bolt-E4B-Q4_K_M.gguf"
)


class _Response:
    def __init__(self, payload):
        self._payload = payload
        self.text = ""

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def _catalog(model_id: str, residency: str) -> dict:
    return {
        "models": [
            {
                "product": {
                    "modelId": model_id,
                    "acquisitionState": {
                        "residencyState": {"_tag": residency}
                    },
                }
            }
        ]
    }


def test_magnitude_ready_requires_model_listed_and_ready(monkeypatch) -> None:
    base_url = "http://127.0.0.1:10100/inference/v1"
    monkeypatch.setattr(
        launcher.httpx,
        "get",
        lambda url, timeout=3.0: _Response(
            {"data": [{"id": "other/model.gguf"}]}
        ),
    )
    ready, reason = launcher._magnitude_ready(base_url, MODEL_ID)
    assert ready is False
    assert "not listed" in reason

    def model_list(url, timeout=3.0):
        if url.endswith("/models"):
            return _Response({"data": [{"id": MODEL_ID}]})
        assert url.endswith("/health")
        return _Response({"id": "acn-test"})

    monkeypatch.setattr(launcher.httpx, "get", model_list)
    monkeypatch.setattr(
        launcher,
        "_magnitude_rpc",
        lambda origin, acn_id, tag, timeout: _catalog(MODEL_ID, "Loading"),
    )
    ready, reason = launcher._magnitude_ready(base_url, MODEL_ID)
    assert ready is False
    assert "Loading" in reason
    monkeypatch.setattr(
        launcher,
        "_magnitude_rpc",
        lambda origin, acn_id, tag, timeout: _catalog(MODEL_ID, "Ready"),
    )
    assert launcher._magnitude_ready(base_url, MODEL_ID) == (True, "")


def test_find_magnitude_cli_falls_back_to_local_appdata(
    tmp_path, monkeypatch
) -> None:
    exe = tmp_path / "Programs" / "Magnitude CLI" / "magnitude.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("", encoding="utf-8")
    monkeypatch.delenv("ULTRON_MAGNITUDE_COMMAND", raising=False)
    monkeypatch.setattr(launcher.shutil, "which", lambda name: None)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert launcher._find_magnitude_cli() == str(exe)


def test_find_magnitude_cli_respects_override(tmp_path, monkeypatch) -> None:
    exe = tmp_path / "custom-magnitude.exe"
    exe.write_text("", encoding="utf-8")
    monkeypatch.setenv("ULTRON_MAGNITUDE_COMMAND", str(exe))
    assert launcher._find_magnitude_cli() == str(exe)


def _magnitude_env(tmp_path, monkeypatch, home):
    home.mkdir()
    monkeypatch.setattr(launcher, "HOME_DIR", home)
    monkeypatch.delenv("ULTRON_LOCAL_PROVIDER", raising=False)
    monkeypatch.setenv(
        "ULTRON_MAGNITUDE_BASE_URL",
        "http://127.0.0.1:10100/inference/v1",
    )
    monkeypatch.setenv("ULTRON_LOCAL_MODEL_ID", MODEL_ID)
    monkeypatch.setattr(
        launcher, "_find_magnitude_cli", lambda: "C:/fake/magnitude.exe"
    )
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)


def test_ensure_magnitude_waits_for_model_ready(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    _magnitude_env(tmp_path, monkeypatch, home)
    monkeypatch.setattr(launcher, "_port_open", lambda host, port: True)
    states = iter(
        [
            (False, "residencyState=Unloaded; waiting for Ready"),
            (False, "residencyState=Loading; waiting for Ready"),
            (True, ""),
        ]
    )
    checks: list[tuple[bool, str]] = []

    def fake_ready(base_url, model):
        result = next(states)
        checks.append(result)
        return result

    monkeypatch.setattr(launcher, "_magnitude_ready", fake_ready)
    runs: list[list[str]] = []

    class Result:
        returncode = 0

    def fake_run(cmd, **kwargs):
        runs.append(cmd)
        return Result()

    monkeypatch.setattr(launcher.subprocess, "run", fake_run)
    assert launcher._ensure_magnitude(_log()) is True
    assert len(checks) == 3
    assert runs and runs[0][1:4] == ["models", "load", MODEL_ID]


def test_ensure_magnitude_does_not_reload_a_loading_model(
    tmp_path, monkeypatch
) -> None:
    home = tmp_path / "home"
    _magnitude_env(tmp_path, monkeypatch, home)
    monkeypatch.setattr(launcher, "_port_open", lambda host, port: True)
    states = iter(
        [
            (False, "residencyState=Loading; waiting for Ready"),
            (True, ""),
        ]
    )
    monkeypatch.setattr(
        launcher, "_magnitude_ready", lambda base_url, model: next(states)
    )
    monkeypatch.setattr(
        launcher.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("loading model must not reload"),
    )
    assert launcher._ensure_magnitude(_log()) is True


def test_ensure_magnitude_starts_service_when_port_closed(
    tmp_path, monkeypatch
) -> None:
    home = tmp_path / "home"
    _magnitude_env(tmp_path, monkeypatch, home)
    ports = iter([False, True])
    monkeypatch.setattr(
        launcher, "_port_open", lambda host, port: next(ports)
    )
    states = iter([(False, "not reachable"), (True, "")])
    monkeypatch.setattr(
        launcher, "_magnitude_ready", lambda base_url, model: next(states)
    )
    popen_calls: list[list[str]] = []

    class Process:
        returncode = 0

        def poll(self):
            return None

    def fake_popen(cmd, **kwargs):
        popen_calls.append(cmd)
        return Process()

    monkeypatch.setattr(launcher.subprocess, "Popen", fake_popen)
    run_calls: list[list[str]] = []

    class Result:
        returncode = 0

    def fake_run(cmd, **kwargs):
        run_calls.append(cmd)
        return Result()

    monkeypatch.setattr(launcher.subprocess, "run", fake_run)
    assert launcher._ensure_magnitude(_log()) is True
    assert popen_calls == [["C:/fake/magnitude.exe", "serve"]]
    assert run_calls == [
        ["C:/fake/magnitude.exe", "models", "load", MODEL_ID]
    ]
