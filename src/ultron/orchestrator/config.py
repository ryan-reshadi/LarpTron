"""Validated configuration for the OpenUltron orchestrator.

Every value has a safe default. Secrets never live here: an API key or token
is read from the environment by the runtime adapter, and configuration only
names the environment variable.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

from ultron.orchestrator.models import Lane, OrchestratorError


class ConfigError(OrchestratorError):
    """A configuration value is invalid; the message names it and why."""


DEFAULT_HOME = Path.home() / ".openjarvis"
DEFAULT_WORKSPACE_ROOT = DEFAULT_HOME / "workspaces"
DEFAULT_MODELS_FILE = DEFAULT_HOME / "orchestrator-models.json"
DEFAULT_CHECKS_FILE = DEFAULT_HOME / "orchestrator-checks.json"

# Magnitude's loopback OpenAI-compatible inference API.
DEFAULT_MAGNITUDE_BASE_URL = "http://127.0.0.1:10100/inference/v1"
# Initial local candidate, verified with GET /models on Magnitude. Override with
# ULTRON_LOCAL_MODEL_ID; an exact id returned by Magnitude is required.
DEFAULT_LOCAL_MODEL_ID = (
    "hf:nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-4GB/"
    "Nemotron-3.5-Bolt-E4B-Q4_K_M.gguf"
)

# risky shell commands and protected directories are refused before any
# runtime sees them.
DEFAULT_PROTECTED_PATHS = (
    "~/.ssh",
    "~/.gnupg",
    "~/.aws",
    "~/.openjarvis/cloud-keys.env",
    "~/.openjarvis/.env",
    "~/.omniroute",
)


def _bool(environ: Mapping[str, str], name: str, default: bool) -> bool:
    raw = environ.get(name)
    if raw is None or raw == "":
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be a boolean, not {raw!r}")


def _int(
    environ: Mapping[str, str], name: str, default: int, low: int, high: int
) -> int:
    raw = environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a whole number, not {raw!r}") from exc
    if value < low or value > high:
        raise ConfigError(f"{name} must be between {low} and {high}, not {value}")
    return value


def _float(
    environ: Mapping[str, str], name: str, default: float, low: float, high: float
) -> float:
    raw = environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, not {raw!r}") from exc
    if value < low or value > high:
        raise ConfigError(f"{name} must be between {low} and {high}, not {value}")
    return value


@dataclass
class OrchestratorConfig:
    """Runtime settings. Built from the environment, validated once."""

    db_path: str = str(DEFAULT_HOME / "orchestrator.db")
    workspace_root: str = str(DEFAULT_WORKSPACE_ROOT)
    project_root: str = ""
    models_path: str = str(DEFAULT_MODELS_FILE)
    checks_path: str = str(DEFAULT_CHECKS_FILE)
    runtime: str = "none"
    opencode_command: str = "opencode"
    opencode_base_url: str = ""
    opencode_api_key_env: str = "OPENCODE_API_KEY"
    opencode_start_server: bool = False
    paid_inference_authorized: bool = False
    authorized_providers: tuple[str, ...] = ()
    require_review: bool = True
    # The scheduler reviews the integrated diff. CIM can also review before it
    # integrates; that gate is off by default so a change is reviewed once.
    cim_pre_review: bool = False
    allow_unverified_checks: bool = False
    max_conflict_revisions: int = 3
    session_timeout: float = 900.0
    max_prompt_chars: int = 24000
    recent_messages: int = 8
    protected_paths: tuple[str, ...] = DEFAULT_PROTECTED_PATHS
    lane_concurrency: dict[str, int] = field(default_factory=dict)
    lane_poll_seconds: float = 0.25
    project_checks: list[str] = field(default_factory=list)
    # Checks run in a confined environment. These two settings control it.
    check_timeout: float = 900.0
    check_env_passthrough: tuple[str, ...] = ()
    approval_required_risk: str = "high"
    telemetry: bool = False
    # Local text interpretation layer (Magnitude-backed by default from env).
    local_provider: str = "none"
    magnitude_base_url: str = DEFAULT_MAGNITUDE_BASE_URL
    local_model: str = DEFAULT_LOCAL_MODEL_ID
    local_temperature: float = 0.0
    local_max_tokens: int = 600
    local_timeout: float = 30.0
    local_model_check_ttl: float = 30.0
    local_reasoning_effort: str = "none"
    local_prompt_path: str = ""
    local_max_recent_entities: int = 5
    local_max_relevant_entities: int = 10

    def __post_init__(self) -> None:
        if not self.lane_concurrency:
            self.lane_concurrency = {lane.value: 1 for lane in Lane}
        self.lane_concurrency.setdefault(Lane.INTERACTIVE.value, 1)
        self.lane_concurrency.setdefault(Lane.IMPLEMENTATION.value, 1)
        self.lane_concurrency.setdefault(Lane.REVIEW.value, 1)
        self.lane_concurrency.setdefault(Lane.INTEGRATION.value, 1)
        self.lane_concurrency.setdefault(Lane.PLANNING.value, 1)
        self.lane_concurrency.setdefault(Lane.MAINTENANCE.value, 1)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> OrchestratorConfig:
        env = environ if environ is not None else os.environ
        home = Path(env.get("ULTRON_HOME") or DEFAULT_HOME).expanduser()
        project_root = env.get("ULTRON_PROJECT_ROOT") or os.getcwd()
        authorized = tuple(
            item.strip()
            for item in (env.get("ULTRON_PAID_INFERENCE_PROVIDERS") or "").split(",")
            if item.strip()
        )
        config = cls(
            db_path=str(home / "orchestrator.db"),
            workspace_root=str(home / "workspaces"),
            project_root=str(Path(project_root).expanduser().resolve()),
            models_path=str(home / "orchestrator-models.json"),
            checks_path=str(home / "orchestrator-checks.json"),
            runtime=(env.get("ULTRON_ORCHESTRATOR_RUNTIME") or "none").strip().lower(),
            opencode_command=env.get("ULTRON_OPENCODE_COMMAND") or "opencode",
            opencode_base_url=(env.get("ULTRON_OPENCODE_URL") or "")
            .strip()
            .rstrip("/"),
            opencode_api_key_env="OPENCODE_API_KEY",
            opencode_start_server=_bool(env, "ULTRON_OPENCODE_START_SERVER", False),
            paid_inference_authorized=_bool(
                env, "ULTRON_PAID_INFERENCE_AUTHORIZED", False
            ),
            authorized_providers=authorized,
            require_review=_bool(env, "ULTRON_REQUIRE_REVIEW", True),
            cim_pre_review=_bool(env, "ULTRON_CIM_PRE_REVIEW", False),
            allow_unverified_checks=_bool(env, "ULTRON_ALLOW_UNVERIFIED_CHECKS", False),
            max_conflict_revisions=_int(env, "ULTRON_MAX_CONFLICT_REVISIONS", 3, 0, 20),
            session_timeout=_float(env, "ULTRON_SESSION_TIMEOUT", 900.0, 5.0, 86400.0),
            max_prompt_chars=_int(env, "ULTRON_MAX_PROMPT_CHARS", 24000, 1000, 400000),
            recent_messages=_int(env, "ULTRON_RECENT_MESSAGES", 8, 1, 200),
            lane_poll_seconds=_float(env, "ULTRON_LANE_POLL", 0.25, 0.01, 60.0),
            project_checks=projects_checks_from_env(env)
            or load_checks_file(str(home / "orchestrator-checks.json")),
            check_timeout=_float(env, "ULTRON_CHECK_TIMEOUT", 900.0, 1.0, 86400.0),
            check_env_passthrough=tuple(
                part.strip()
                for part in (env.get("ULTRON_CHECK_ENV_PASSTHROUGH") or "").split(",")
                if part.strip()
            ),
            local_provider=(env.get("ULTRON_LOCAL_PROVIDER") or "magnitude")
            .strip()
            .lower(),
            magnitude_base_url=(
                env.get("ULTRON_MAGNITUDE_BASE_URL") or DEFAULT_MAGNITUDE_BASE_URL
            )
            .strip()
            .rstrip("/"),
            local_model=(
                env.get("ULTRON_LOCAL_MODEL_ID") or DEFAULT_LOCAL_MODEL_ID
            ).strip(),
            local_temperature=_float(
                env, "ULTRON_LOCAL_TEMPERATURE", 0.0, 0.0, 2.0
            ),
            local_max_tokens=_int(
                env, "ULTRON_LOCAL_MAX_TOKENS", 600, 16, 8192
            ),
            local_timeout=_float(env, "ULTRON_LOCAL_TIMEOUT", 30.0, 1.0, 300.0),
            local_model_check_ttl=_float(
                env, "ULTRON_LOCAL_MODEL_CHECK_TTL", 30.0, 0.0, 3600.0
            ),
            local_reasoning_effort=(
                env.get("ULTRON_LOCAL_REASONING_EFFORT") or "none"
            )
            .strip()
            .lower(),
            local_prompt_path=(env.get("ULTRON_LOCAL_PROMPT_PATH") or "").strip(),
            local_max_recent_entities=_int(
                env, "ULTRON_LOCAL_MAX_RECENT_ENTITIES", 5, 1, 20
            ),
            local_max_relevant_entities=_int(
                env, "ULTRON_LOCAL_MAX_RELEVANT_ENTITIES", 10, 1, 20
            ),
        )
        overrides = env.get("ULTRON_LANE_CONCURRENCY")
        if overrides:
            try:
                parsed = json.loads(overrides)
            except json.JSONDecodeError as exc:
                raise ConfigError(
                    "ULTRON_LANE_CONCURRENCY must be a JSON object of lane to count"
                ) from exc
            if not isinstance(parsed, dict):
                raise ConfigError("ULTRON_LANE_CONCURRENCY must be a JSON object")
            for lane, count in parsed.items():
                if lane not in {item.value for item in Lane}:
                    raise ConfigError(
                        f"unknown lane {lane!r} in ULTRON_LANE_CONCURRENCY"
                    )
                if not isinstance(count, int) or count < 1 or count > 16:
                    raise ConfigError(
                        f"lane {lane!r} concurrency must be 1..16, not {count!r}"
                    )
                config.lane_concurrency[lane] = count
        config.validate()
        return config

    def validate(self) -> None:
        if self.runtime not in {"none", "opencode", "fake"}:
            raise ConfigError(
                "ULTRON_ORCHESTRATOR_RUNTIME must be one of none, opencode, fake"
            )
        if not self.db_path:
            raise ConfigError("ULTRON_ORCHESTRATOR_DB path is empty")
        if not self.workspace_root:
            raise ConfigError("ULTRON_ORCHESTRATOR_WORKSPACE_ROOT is empty")
        if self.max_conflict_revisions < 0:
            raise ConfigError("ULTRON_MAX_CONFLICT_REVISIONS cannot be negative")
        if self.paid_inference_authorized and not self.authorized_providers:
            raise ConfigError(
                "ULTRON_PAID_INFERENCE_AUTHORIZED=1 needs "
                "ULTRON_PAID_INFERENCE_PROVIDERS to name each provider"
            )
        if self.opencode_base_url and not self.opencode_base_url.startswith(
            ("http://", "https://")
        ):
            raise ConfigError("ULTRON_OPENCODE_URL must start with http:// or https://")
        for lane in Lane:
            if self.lane_concurrency.get(lane.value, 0) < 1:
                raise ConfigError(
                    f"lane {lane.value} needs a concurrency of at least 1"
                )
        if not 1.0 <= float(self.check_timeout) <= 86400.0:
            raise ConfigError(
                "ULTRON_CHECK_TIMEOUT must be between 1 and 86400 seconds"
            )
        for name in self.check_env_passthrough:
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
                raise ConfigError(
                    "ULTRON_CHECK_ENV_PASSTHROUGH must list plain variable names, "
                    f"not {name!r}"
                )
        if self.local_provider not in {"none", "magnitude"}:
            raise ConfigError(
                "ULTRON_LOCAL_PROVIDER must be one of none or magnitude, "
                f"not {self.local_provider!r}"
            )
        if not self.magnitude_base_url.startswith(("http://", "https://")):
            raise ConfigError(
                "ULTRON_MAGNITUDE_BASE_URL must start with http:// or https://"
            )
        parsed_magnitude = urlparse(self.magnitude_base_url)
        if (parsed_magnitude.hostname or "").lower() not in {
            "127.0.0.1",
            "localhost",
            "::1",
        }:
            raise ConfigError(
                "ULTRON_MAGNITUDE_BASE_URL must use loopback so Magnitude's "
                "network access is never enabled by OpenUltron"
            )
        if self.local_provider == "magnitude" and not self.local_model.strip():
            raise ConfigError(
                "ULTRON_LOCAL_MODEL_ID is required for the Magnitude provider; "
                "use an exact id from GET /inference/v1/models"
            )
        if not 0.0 <= float(self.local_temperature) <= 2.0:
            raise ConfigError("ULTRON_LOCAL_TEMPERATURE must be between 0 and 2")
        if not 16 <= int(self.local_max_tokens) <= 8192:
            raise ConfigError("ULTRON_LOCAL_MAX_TOKENS must be between 16 and 8192")
        if not 1.0 <= float(self.local_timeout) <= 300.0:
            raise ConfigError("ULTRON_LOCAL_TIMEOUT must be between 1 and 300")
        if not 0.0 <= float(self.local_model_check_ttl) <= 3600.0:
            raise ConfigError(
                "ULTRON_LOCAL_MODEL_CHECK_TTL must be between 0 and 3600"
            )
        if str(self.local_reasoning_effort).lower() not in {
            "",
            "none",
            "low",
            "medium",
            "high",
        }:
            raise ConfigError(
                "ULTRON_LOCAL_REASONING_EFFORT must be none, low, medium or high"
            )
        if not 1 <= int(self.local_max_recent_entities) <= 20:
            raise ConfigError(
                "ULTRON_LOCAL_MAX_RECENT_ENTITIES must be between 1 and 20"
            )
        if not 1 <= int(self.local_max_relevant_entities) <= 20:
            raise ConfigError(
                "ULTRON_LOCAL_MAX_RELEVANT_ENTITIES must be between 1 and 20"
            )

    def payments_blocked(self) -> bool:
        return not self.paid_inference_authorized

    def to_public_dict(self) -> dict[str, Any]:
        """Configuration for the UI and diagnostics. No secrets, no paths to keys."""
        return {
            "runtime": self.runtime,
            "opencode_base_url": self.opencode_base_url,
            "project_root": self.project_root,
            "workspace_root": self.workspace_root,
            "paid_inference_authorized": self.paid_inference_authorized,
            "authorized_providers": list(self.authorized_providers),
            "require_review": self.require_review,
            "cim_pre_review": self.cim_pre_review,
            "allow_unverified_checks": self.allow_unverified_checks,
            "max_conflict_revisions": self.max_conflict_revisions,
            "lane_concurrency": dict(self.lane_concurrency),
            "project_checks": list(self.project_checks),
            "check_timeout": self.check_timeout,
            "check_env_passthrough": list(self.check_env_passthrough),
            "models_path": self.models_path,
            "checks_path": self.checks_path,
            "local_provider": self.local_provider,
            "magnitude_base_url": self.magnitude_base_url,
            "local_model": self.local_model,
            "local_temperature": self.local_temperature,
            "local_max_tokens": self.local_max_tokens,
            "local_timeout": self.local_timeout,
            "local_reasoning_effort": self.local_reasoning_effort,
            "local_prompt_path": self.local_prompt_path,
        }


def projects_checks_from_env(env: Mapping[str, str]) -> list[str]:
    raw = (env.get("ULTRON_PROJECT_CHECKS") or "").strip()
    return [part.strip() for part in raw.split(";") if part.strip()]


def load_checks_file(path: str) -> list[str]:
    """Optional JSON list of check commands, used when the env var is empty."""
    file_path = Path(path)
    if not file_path.exists():
        return []
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
        raise ConfigError(f"{path} must be a JSON list of command strings")
    return data


__all__ = [
    "ConfigError",
    "DEFAULT_LOCAL_MODEL_ID",
    "DEFAULT_MAGNITUDE_BASE_URL",
    "DEFAULT_MODELS_FILE",
    "DEFAULT_PROTECTED_PATHS",
    "DEFAULT_WORKSPACE_ROOT",
    "OrchestratorConfig",
    "load_checks_file",
]
