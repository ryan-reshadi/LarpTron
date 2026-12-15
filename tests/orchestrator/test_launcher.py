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


def test_load_env_file_sets_defaults_and_keeps_quoted_commands(
    tmp_path, monkeypatch
) -> None:
    env_file = tmp_path / "orchestrator.env"
    env_file.write_text(
        "# local settings\n"
        "ULTRON_ORCHESTRATOR_RUNTIME=opencode\n"
        'ULTRON_PROJECT_CHECKS="C:\\venv\\python.exe" -m pytest -q\n'
        "ULTRON_QUOTED='value'\n"
        "not a setting\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("ULTRON_ORCHESTRATOR_RUNTIME", raising=False)
    monkeypatch.delenv("ULTRON_PROJECT_CHECKS", raising=False)
    monkeypatch.delenv("ULTRON_QUOTED", raising=False)
    launcher.load_env_file(env_file)
    assert os.environ["ULTRON_ORCHESTRATOR_RUNTIME"] == "opencode"
    assert (
        os.environ["ULTRON_PROJECT_CHECKS"]
        == '"C:\\venv\\python.exe" -m pytest -q'
    )
    assert os.environ["ULTRON_QUOTED"] == "value"
    monkeypatch.setenv("ULTRON_ORCHESTRATOR_RUNTIME", "custom")
    launcher.load_env_file(env_file)
    assert os.environ["ULTRON_ORCHESTRATOR_RUNTIME"] == "custom"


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
    ready = {
        "runtime": "opencode",
        "models": [{"model": "free-model"}],
        "config": {},
        "lanes": {},
    }
    monkeypatch.setattr(launcher, "_api_status", lambda: ready)
    monkeypatch.setattr(
        launcher,
        "_port_open",
        lambda host, port: pytest.fail("port check should not run"),
    )
    assert launcher._ensure_api(_log()) is True


def test_ensure_api_does_not_restart_a_busy_api(monkeypatch) -> None:
    busy = {
        "runtime": "none",
        "models": [],
        "config": {},
        "lanes": {"implementation": {"queued": 2, "running": 1}},
    }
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
    ready = {
        "runtime": "opencode",
        "models": [{"model": "free-model"}],
        "config": {},
        "lanes": {},
    }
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
    idle = {"runtime": "none", "models": [], "config": {}, "lanes": {}}
    ready = {
        "runtime": "opencode",
        "models": [{"model": "free-model"}],
        "config": {},
        "lanes": {},
    }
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
    monkeypatch.setattr(launcher, "_preflight_magnitude", lambda log: True)
    api_calls: list[bool] = []

    def fake_api(log, *, per_workspace_servers=False):
        api_calls.append(per_workspace_servers)
        return True

    monkeypatch.setattr(launcher, "_ensure_api", fake_api)
    monkeypatch.setattr(launcher, "_ensure_hud", lambda log: True)
    assert launcher.main([]) == 0
    assert api_calls == [True]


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


def test_preflight_magnitude_requires_model_listed(monkeypatch) -> None:
    class Response:
        def __init__(self, ids):
            self._ids = ids

        def raise_for_status(self):
            return None

        def json(self):
            return {"data": [{"id": item} for item in self._ids]}

    monkeypatch.setenv(
        "ULTRON_LOCAL_MODEL_ID",
        "hf:nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-4GB/"
        "Nemotron-3.5-Bolt-E4B-Q4_K_M.gguf",
    )
    monkeypatch.setattr(
        launcher.httpx,
        "get",
        lambda url, timeout=3.0: Response(["other/model.gguf"]),
    )
    assert launcher._preflight_magnitude(_log()) is False
    monkeypatch.setattr(
        launcher.httpx,
        "get",
        lambda url, timeout=3.0: Response(
            [
                "hf:nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-4GB/"
                "Nemotron-3.5-Bolt-E4B-Q4_K_M.gguf"
            ]
        ),
    )
    assert launcher._preflight_magnitude(_log()) is True
