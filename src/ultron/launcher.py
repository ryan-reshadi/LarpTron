"""One-command launcher for OpenUltron (used by ``Start Ultron.cmd``).

Starts every local service Ultron needs, in order:

1. OpenCode's background service (discovered through its CLI). When no service
   can be found, the API falls back to a private ``opencode serve`` per
   workspace.
2. The Ultron API server on 127.0.0.1:8000 with the orchestrator runtime set to
   ``opencode`` and settings loaded from ``~/.openjarvis/orchestrator.env``.
3. The HUD (Vite dev server) on localhost:5173.

Already-running services are reused. An idle Ultron API server that runs
without the OpenCode runtime is restarted so the configured runtime applies.
Progress is written to ``~/.openjarvis/start.log`` because ``pythonw`` has no
console.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]
HOME_DIR = Path.home() / ".openjarvis"
API_PORT = 8000
HUD_PORT = 5173
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
LOG = logging.getLogger("ultron.launcher")

_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def load_env_file(path: Path) -> None:
    """Load ``KEY=VALUE`` lines as defaults (an existing env var wins)."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        if not _ENV_KEY.match(key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if value:
            os.environ.setdefault(key, value)


def _seed_models_file(log: logging.Logger) -> None:
    """Create the free-model registry from the example on a fresh install."""
    target = HOME_DIR / "orchestrator-models.json"
    if target.exists():
        return
    example = (
        ROOT / "configs" / "ultron" / "examples" / "orchestrator-models.example.json"
    )
    if not example.is_file():
        log.warning("Model registry %s is missing and no example exists", target)
        return
    try:
        target.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
        log.info("Created %s from the example registry", target)
    except OSError as exc:
        log.warning("Could not create %s: %s", target, exc)


def _preflight_free_registry(log: logging.Logger) -> bool:
    """Verify the model registry contains only allowed free hosted models."""
    target = HOME_DIR / "orchestrator-models.json"
    if not target.is_file():
        log.error("Model registry %s is missing", target)
        return False
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.error("Model registry %s is not valid JSON: %s", target, exc)
        return False
    models = data.get("models") if isinstance(data, dict) else data
    if not isinstance(models, list):
        log.error("Model registry %s must contain a models list", target)
        return False
    free = [
        item
        for item in models
        if isinstance(item, dict)
        and str(item.get("cost_class") or "").lower() == "free"
        and str(item.get("provider") or "").lower() not in {
            "ollama",
            "llamacpp",
            "llama.cpp",
            "vllm",
            "lmstudio",
            "lm-studio",
            "local",
            "mlx",
        }
    ]
    ignored = len(models) - len(free)
    if ignored:
        log.warning(
            "Ignoring %d non-free or local entry(ies) in %s; only verified free "
            "hosted models are eligible",
            ignored,
            target,
        )
    if not free:
        log.error(
            "Model registry %s has no verified free hosted models", target
        )
        return False
    log.info("Free model registry verified: %d eligible model(s)", len(free))
    return True


def _preflight_magnitude(log: logging.Logger) -> bool:
    """Verify Magnitude is running and lists the configured local model.

    The launcher never starts Magnitude and never downloads a model.
    """
    base_url = (
        os.environ.get("ULTRON_MAGNITUDE_BASE_URL")
        or "http://127.0.0.1:10100/inference/v1"
    ).strip().rstrip("/")
    model = (
        os.environ.get("ULTRON_LOCAL_MODEL_ID")
        or "hf:nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-4GB/"
        "Nemotron-3.5-Bolt-E4B-Q4_K_M.gguf"
    ).strip()
    try:
        response = httpx.get(f"{base_url}/models", timeout=3.0)
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.error(
            "Magnitude is not reachable at %s (%s); start Magnitude manually "
            "and try again",
            base_url,
            exc,
        )
        return False
    rows = payload.get("data") if isinstance(payload, dict) else None
    models = [
        str(item.get("id") or "")
        for item in (rows or [])
        if isinstance(item, dict)
    ]
    if model not in models:
        log.error(
            "Configured local model %s is not listed by Magnitude at %s; "
            "available: %s",
            model,
            base_url,
            ", ".join(models) or "none",
        )
        return False
    log.info("Magnitude verified at %s with local model %s", base_url, model)
    return True


def _port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def _api_status(port: int = API_PORT) -> dict[str, Any] | None:
    try:
        response = httpx.get(
            f"http://127.0.0.1:{port}/api/status", timeout=3.0
        )
    except httpx.HTTPError:
        return None
    if response.status_code != 200:
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict) or "runtime" not in body or "config" not in body:
        return None
    return body


def _server_busy(status: dict[str, Any]) -> bool:
    """True only while a job is actually running; queued jobs survive a restart."""
    lanes = status.get("lanes")
    if not isinstance(lanes, dict):
        return False
    for slot in lanes.values():
        if isinstance(slot, dict) and int(slot.get("running") or 0) > 0:
            return True
    return False


def _hud_ok(port: int = HUD_PORT) -> bool:
    try:
        response = httpx.get(f"http://localhost:{port}/", timeout=3.0)
    except httpx.HTTPError:
        return False
    return response.status_code == 200 and "<title>Ultron</title>" in response.text


def _opencode_ok(url: str, password: str) -> bool:
    headers: dict[str, str] = {"Accept": "application/json"}
    if password:
        token = base64.b64encode(
            f"opencode:{password}".encode("utf-8")
        ).decode("ascii")
        headers["Authorization"] = f"Basic {token}"
    try:
        response = httpx.get(f"{url}/api/info", headers=headers, timeout=3.0)
    except httpx.HTTPError:
        return False
    if response.status_code != 200:
        return False
    try:
        data = response.json()
    except ValueError:
        return False
    return isinstance(data, dict) and bool(data.get("version"))


def _ensure_opencode(log: logging.Logger) -> bool:
    """Make sure the shared OpenCode service is reachable.

    Returns True when a shared service is ready. Returns False when the API
    must start a private ``opencode serve`` for each workspace.
    """
    from ultron.orchestrator.runtime import (
        discover_opencode_service,
        find_opencode_cli,
    )

    if _truthy(os.environ.get("ULTRON_OPENCODE_START_SERVER")):
        log.info("OpenCode per-workspace servers are enabled by configuration")
        return False
    url, password = discover_opencode_service()
    if url and _opencode_ok(url, password):
        log.info("OpenCode service is running at %s", url)
        return True
    cli = find_opencode_cli()
    if cli:
        log.info("Starting the OpenCode background service with %s", cli)
        try:
            with open(HOME_DIR / "opencode-service.log", "ab") as out:
                subprocess.run(  # noqa: S603 - fixed argv, no shell
                    [cli, "service", "start"],
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    timeout=30,
                    check=False,
                    creationflags=NOWIN,
                )
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("Could not start the OpenCode service: %s", exc)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            url, password = discover_opencode_service()
            if url and _opencode_ok(url, password):
                log.info("OpenCode service started at %s", url)
                return True
            time.sleep(0.5)
    log.warning(
        "No OpenCode background service is reachable; the API will use a "
        "private opencode serve for each workspace"
    )
    return False


def _stop_ultron_listener(port: int, log: logging.Logger) -> bool:
    """Stop an idle Ultron API process listening on *port*. Never kills other apps."""
    try:
        import psutil
    except ImportError:
        return False
    try:
        connections = psutil.net_connections(kind="tcp")
    except (psutil.Error, OSError):
        return False
    for conn in connections:
        if conn.status != psutil.CONN_LISTEN or not conn.laddr:
            continue
        if conn.laddr.port != port or not conn.pid:
            continue
        try:
            proc = psutil.Process(conn.pid)
            joined = " ".join(proc.cmdline()).lower()
        except psutil.Error:
            return False
        if "ultron" not in joined:
            log.warning("Port %d is held by another program: %s", port, joined[:200])
            return False
        log.info("Stopping idle Ultron API process %d on port %d", conn.pid, port)
        processes = proc.children(recursive=True) + [proc]
        for item in processes:
            try:
                item.terminate()
            except psutil.Error:
                pass
        _gone, alive = psutil.wait_procs(processes, timeout=10)
        for item in alive:
            try:
                item.kill()
            except psutil.Error:
                pass
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and _port_open("127.0.0.1", port):
            time.sleep(0.2)
        return not _port_open("127.0.0.1", port)
    return False


def _ensure_api(
    log: logging.Logger, *, per_workspace_servers: bool = False
) -> bool:
    status = _api_status()
    if status is not None:
        runtime = status.get("runtime")
        models = status.get("models") or []
        if runtime == "opencode" and models:
            log.info(
                "Ultron API is already running on port %d with runtime=opencode "
                "and %d model(s)",
                API_PORT,
                len(models),
            )
            return True
        if _server_busy(status):
            log.warning(
                "Ultron API is busy with runtime=%s; not restarting it now", runtime
            )
            return False
        log.info(
            "Ultron API is running with runtime=%s and no usable OpenCode setup; "
            "restarting it",
            runtime,
        )
        if not _stop_ultron_listener(API_PORT, log):
            log.error("Could not stop the existing Ultron API process")
            return False
    elif _port_open("127.0.0.1", API_PORT):
        log.error("Port %d is held by a program that is not Ultron", API_PORT)
        return False

    python = ROOT / ".venv" / (
        "Scripts/python.exe" if os.name == "nt" else "bin/python"
    )
    if not python.is_file():
        log.error("Ultron Python environment not found at %s", python)
        return False
    env = os.environ.copy()
    env["ULTRON_ORCHESTRATOR_RUNTIME"] = "opencode"
    if per_workspace_servers:
        env["ULTRON_OPENCODE_START_SERVER"] = "1"
    cmd = [
        str(python),
        "-m",
        "ultron.server.orchestrator_app",
        "--host",
        "127.0.0.1",
        "--port",
        str(API_PORT),
    ]
    log.info("Starting Ultron API: %s", " ".join(cmd))
    try:
        with open(HOME_DIR / "server.log", "ab") as out:
            subprocess.Popen(  # noqa: S603 - fixed argv, no shell
                cmd,
                cwd=ROOT,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                creationflags=NOWIN | NEW_GROUP,
            )
    except OSError as exc:
        log.error("Could not start the Ultron API: %s", exc)
        return False
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        status = _api_status()
        if status is not None and status.get("runtime") == "opencode":
            models = status.get("models") or []
            if models:
                log.info(
                    "Ultron API is up on port %d with runtime=opencode and %d model(s)",
                    API_PORT,
                    len(models),
                )
                return True
        time.sleep(0.5)
    log.error(
        "Ultron API did not become ready on port %d; see %s",
        API_PORT,
        HOME_DIR / "server.log",
    )
    return False


def _ensure_hud(log: logging.Logger) -> bool:
    if _hud_ok():
        log.info("HUD is already running at http://localhost:%d/ultron", HUD_PORT)
        return True
    if _port_open("localhost", HUD_PORT):
        log.error("Port %d is held by a program that is not the Ultron HUD", HUD_PORT)
        return False
    frontend = ROOT / "frontend"
    npm = (
        shutil.which("npm.cmd") or shutil.which("npm")
        if os.name == "nt"
        else shutil.which("npm")
    )
    if npm is None or not frontend.is_dir():
        log.error("The frontend or npm is missing; cannot start the HUD")
        return False
    if not (frontend / "node_modules").is_dir():
        log.error("Frontend dependencies are missing; run npm install in %s", frontend)
        return False
    env = os.environ.copy()
    env["VITE_API_URL"] = ""
    env["OPENJARVIS_VITE_PROXY_TARGET"] = f"http://127.0.0.1:{API_PORT}"
    cmd = [
        npm,
        "run",
        "dev",
        "--",
        "--host",
        "127.0.0.1",
        "--port",
        str(HUD_PORT),
        "--strictPort",
    ]
    log.info("Starting HUD: %s", " ".join(cmd))
    try:
        with open(HOME_DIR / "hud.log", "ab") as out:
            subprocess.Popen(  # noqa: S603 - fixed argv, no shell
                cmd,
                cwd=frontend,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                creationflags=NOWIN | NEW_GROUP,
            )
    except OSError as exc:
        log.error("Could not start the HUD: %s", exc)
        return False
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if _hud_ok():
            log.info("HUD is up at http://localhost:%d/ultron", HUD_PORT)
            return True
        time.sleep(0.5)
    log.error("HUD did not become ready; see %s", HOME_DIR / "hud.log")
    return False


def _show_error(message: str) -> None:
    if os.name == "nt" and not _truthy(os.environ.get("ULTRON_NO_DIALOG")):
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, message, "Ultron cannot start", 0x10)
            return
        except Exception:  # noqa: BLE001 - a failed dialog must still log
            pass
    if sys.stderr is not None:
        print(message, file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ultron.launcher")
    parser.add_argument(
        "--open", action="store_true", help="Open the HUD after startup."
    )
    args = parser.parse_args(argv)
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=HOME_DIR / "start.log",
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        load_env_file(HOME_DIR / "orchestrator.env")
        os.environ.setdefault("ULTRON_ORCHESTRATOR_RUNTIME", "opencode")
        os.environ.setdefault("ULTRON_PROJECT_ROOT", str(ROOT.parent))
        os.environ.setdefault("UV_NO_SYNC", "1")
        _seed_models_file(LOG)
        LOG.info("Starting Ultron from %s", ROOT)
        if not _preflight_free_registry(LOG):
            raise RuntimeError(
                "The free hosted model registry is missing or invalid. "
                "Add at least one verified free hosted model to "
                f"{HOME_DIR / 'orchestrator-models.json'}"
            )
        if not _preflight_magnitude(LOG):
            raise RuntimeError(
                "Magnitude is not ready. Start Magnitude on loopback with the "
                "configured Nemotron model, then start Ultron again. "
                "The launcher does not start or download models itself."
            )
        shared_opencode = _ensure_opencode(LOG)
        api_ok = _ensure_api(LOG, per_workspace_servers=not shared_opencode)
        hud_ok = _ensure_hud(LOG)
        if not api_ok or not hud_ok:
            raise RuntimeError("Ultron did not start completely")
        if args.open and not _truthy(os.environ.get("ULTRON_NO_BROWSER")):
            webbrowser.open(f"http://localhost:{HUD_PORT}/ultron")
        if shared_opencode:
            LOG.info("Ultron startup complete")
        else:
            LOG.info(
                "Ultron startup complete; OpenCode will start a private server "
                "for each workspace"
            )
        return 0
    except Exception as exc:  # noqa: BLE001 - show a clear error, always log it
        LOG.exception("Ultron startup failed")
        _show_error(
            f"Ultron could not start.\n\n{exc}\n\n"
            f"See {HOME_DIR / 'start.log'} for details."
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
