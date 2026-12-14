"""Provider/model registry and the zero-spend policy.

The registry describes which hosted models OpenUltron may call and what they
support. The policy is the single gate in front of every inference request:
default state is ``PAID_INFERENCE_DISABLED``, local inference is refused, and
an unknown cost classification fails closed.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from ultron.orchestrator.config import ConfigError, OrchestratorConfig
from ultron.orchestrator.models import PolicyViolation

LOCAL_PROVIDER_NAMES = frozenset(
    {
        "ollama",
        "llamacpp",
        "llama.cpp",
        "vllm",
        "lmstudio",
        "lm-studio",
        "local",
        "localhost",
        "mlx",
        "gemma.cpp",
        "gemmacpp",
    }
)

COST_FREE = "free"
COST_PAID = "paid"
COST_UNKNOWN = "unknown"


class ProviderUnavailable(PolicyViolation):
    """No eligible provider/model can take the work right now."""

    code = "BLOCKED_PROVIDER_UNAVAILABLE"


class CostDecision(str, Enum):
    ALLOWED = "allowed"
    BLOCKED_PAID_DISABLED = "blocked_paid_inference_disabled"
    BLOCKED_PAID_UNAUTHORIZED = "blocked_paid_not_authorized"
    BLOCKED_LOCAL = "blocked_local_inference"
    BLOCKED_UNKNOWN_COST = "blocked_cost_unknown"
    BLOCKED_UNVERIFIED_FREE = "blocked_free_not_verified"


@dataclass(frozen=True)
class ModelEntry:
    """One model this install may use. Metadata is declared, never guessed."""

    provider: str
    model: str
    cost_class: str = COST_UNKNOWN
    source: str = "operator"
    context_size: int = 0
    tools: bool = False
    streaming: bool = False
    vision: bool = False
    max_concurrency: int = 1
    rate_limit_rpm: int = 0
    notes: str = ""
    capability_checked_at: float = 0.0
    capability: Mapping[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> tuple[str, str]:
        return (self.provider, self.model)

    @property
    def label(self) -> str:
        return f"{self.provider}/{self.model}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "cost_class": self.cost_class,
            "source": self.source,
            "context_size": self.context_size,
            "tools": self.tools,
            "streaming": self.streaming,
            "vision": self.vision,
            "max_concurrency": self.max_concurrency,
            "rate_limit_rpm": self.rate_limit_rpm,
            "notes": self.notes,
            "capability_checked_at": self.capability_checked_at,
            "capability": dict(self.capability),
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> ModelEntry:
        if not isinstance(data, Mapping):
            raise ConfigError("each model entry must be a JSON object")
        provider = str(data.get("provider") or "").strip()
        model = str(data.get("model") or "").strip()
        if not provider or not model:
            raise ConfigError("each model entry needs a provider and a model")
        cost = str(data.get("cost_class") or COST_UNKNOWN).strip().lower()
        if cost not in {COST_FREE, COST_PAID, COST_UNKNOWN}:
            raise ConfigError(
                f"model {provider}/{model} has cost_class {cost!r}; "
                "use free, paid or unknown"
            )
        return cls(
            provider=provider,
            model=model,
            cost_class=cost,
            source=str(data.get("source") or "operator")[:120],
            context_size=int(data.get("context_size") or 0),
            tools=bool(data.get("tools")),
            streaming=bool(data.get("streaming")),
            vision=bool(data.get("vision")),
            max_concurrency=max(1, int(data.get("max_concurrency") or 1)),
            rate_limit_rpm=max(0, int(data.get("rate_limit_rpm") or 0)),
            notes=str(data.get("notes") or "")[:500],
            capability=dict(data.get("capability") or {}),
        )


class ModelRegistry:
    """Ordered catalogue of permitted models, plus observed availability."""

    def __init__(
        self,
        entries: Iterable[ModelEntry],
        *,
        store: Any = None,
    ) -> None:
        self._entries: list[ModelEntry] = list(entries)
        self._store = store

    @classmethod
    def from_file(cls, path: str, *, store: Any = None) -> ModelRegistry:
        file_path = Path(path).expanduser()
        if not file_path.exists():
            return cls([], store=store)
        try:
            data = json.loads(file_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"{path} is not valid JSON: {exc}") from exc
        if isinstance(data, Mapping):
            data = data.get("models") or []
        if not isinstance(data, list):
            raise ConfigError(f"{path} must contain a list of models")
        return cls([ModelEntry.from_mapping(item) for item in data], store=store)

    def entries(self) -> list[ModelEntry]:
        return list(self._entries)

    def get(self, provider: str, model: str) -> ModelEntry | None:
        for entry in self._entries:
            if entry.provider == provider and entry.model == model:
                return entry
        return None

    def set_entries(self, entries: Iterable[ModelEntry]) -> None:
        self._entries = list(entries)

    def state_of(self, entry: ModelEntry) -> dict[str, Any]:
        if self._store is None:
            return {"status": "unknown"}
        for row in self._store.provider_states():
            if row["provider"] == entry.provider and row["model"] == entry.model:
                return row
        return {"status": "unknown", "reason": "", "retry_after": 0.0}

    def is_available(self, entry: ModelEntry, *, now: float | None = None) -> bool:
        state = self.state_of(entry)
        clock = time.time() if now is None else now
        if state.get("status") in {"ok", "unknown", "probe_ok"}:
            return True
        retry_after = float(state.get("retry_after") or 0.0)
        # An unavailable model becomes eligible again only after its backoff.
        return retry_after > 0 and clock >= retry_after

    def mark_unavailable(
        self,
        entry: ModelEntry,
        reason: str,
        *,
        retry_after_seconds: float = 60.0,
    ) -> None:
        if self._store is not None:
            self._store.record_provider_state(
                entry.provider,
                entry.model,
                status="unavailable",
                reason=reason,
                retry_after=time.time() + max(0.0, retry_after_seconds),
            )

    def mark_available(self, entry: ModelEntry) -> None:
        if self._store is not None:
            self._store.record_provider_state(
                entry.provider, entry.model, status="ok", reason=""
            )

    def record_capability(self, entry: ModelEntry, results: Mapping[str, Any]) -> None:
        """Record a capability test result against the entry (in memory)."""
        updated: list[ModelEntry] = []
        for item in self._entries:
            if item.key == entry.key:
                item = ModelEntry(
                    provider=item.provider,
                    model=item.model,
                    cost_class=item.cost_class,
                    source=item.source,
                    context_size=item.context_size,
                    tools=item.tools,
                    streaming=item.streaming,
                    vision=item.vision,
                    max_concurrency=item.max_concurrency,
                    rate_limit_rpm=item.rate_limit_rpm,
                    notes=item.notes,
                    capability_checked_at=time.time(),
                    capability=dict(results),
                )
            updated.append(item)
        self._entries = updated

    def eligible(
        self,
        *,
        require_tools: bool = False,
        require_streaming: bool = False,
        min_context: int = 0,
        policy: "ZeroSpendPolicy | None" = None,
        now: float | None = None,
    ) -> list[ModelEntry]:
        """Models that pass capability needs, availability and cost policy."""
        found: list[ModelEntry] = []
        for entry in self._entries:
            if require_tools and not entry.tools:
                continue
            if require_streaming and not entry.streaming:
                continue
            if entry.context_size and entry.context_size < min_context:
                continue
            if not self.is_available(entry, now=now):
                continue
            if policy is not None and not policy.decide(entry).allowed:
                continue
            found.append(entry)
        return found

    def snapshot(self) -> list[dict[str, Any]]:
        result = []
        for entry in self._entries:
            state = self.state_of(entry)
            item = entry.to_dict()
            item["availability"] = state.get("status", "unknown")
            item["availability_reason"] = state.get("reason", "")
            result.append(item)
        return result


@dataclass(frozen=True)
class CostVerdict:
    decision: CostDecision
    reason: str = ""
    requires_user_authorization: bool = False

    @property
    def allowed(self) -> bool:
        return self.decision is CostDecision.ALLOWED

    @property
    def blocked_state(self) -> str:
        if self.decision is CostDecision.ALLOWED:
            return ""
        return "BLOCKED_PROVIDER_UNAVAILABLE"

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "decision": self.decision.value,
            "reason": self.reason,
            "requires_user_authorization": self.requires_user_authorization,
        }


class ZeroSpendPolicy:
    """The one gate before inference. Default deny for anything that can bill."""

    def __init__(self, config: OrchestratorConfig, store: Any = None) -> None:
        self.config = config
        self.store = store

    def _authorized_in_store(self, entry: ModelEntry) -> bool:
        if self.store is None:
            return False
        for row in self.store.paid_authorizations():
            if not row["authorized"]:
                continue
            if row["provider"] != entry.provider:
                continue
            if row["model"] in {"*", entry.model}:
                return True
        return False

    def decide(self, entry: ModelEntry) -> CostVerdict:
        provider = entry.provider.strip().lower()
        if provider in LOCAL_PROVIDER_NAMES:
            return CostVerdict(
                CostDecision.BLOCKED_LOCAL,
                f"{entry.label} is local inference; OpenUltron does not run a "
                "local model for reasoning",
            )
        if entry.cost_class == COST_FREE:
            return CostVerdict(CostDecision.ALLOWED)
        if entry.cost_class == COST_PAID:
            if not self.config.paid_inference_authorized:
                return CostVerdict(
                    CostDecision.BLOCKED_PAID_DISABLED,
                    f"{entry.label} is paid and paid inference is disabled "
                    "(set ULTRON_PAID_INFERENCE_AUTHORIZED=1 with "
                    "ULTRON_PAID_INFERENCE_PROVIDERS)",
                    True,
                )
            if provider not in {
                name.strip().lower() for name in self.config.authorized_providers
            }:
                return CostVerdict(
                    CostDecision.BLOCKED_PAID_UNAUTHORIZED,
                    f"{entry.label} is paid; provider {entry.provider} is not in "
                    "ULTRON_PAID_INFERENCE_PROVIDERS",
                    True,
                )
            if not self._authorized_in_store(entry):
                return CostVerdict(
                    CostDecision.BLOCKED_PAID_UNAUTHORIZED,
                    f"{entry.label} is paid and has no recorded authorization",
                    True,
                )
            return CostVerdict(CostDecision.ALLOWED, "paid provider authorized")
        return CostVerdict(
            CostDecision.BLOCKED_UNKNOWN_COST,
            f"{entry.label} has no verified cost classification; refusing to guess",
        )

    def authorize(
        self, entry: ModelEntry, *, purpose: str = "inference"
    ) -> CostVerdict:
        """Decide, audit the decision, and raise when blocked."""
        verdict = self.decide(entry)
        if self.store is not None:
            self.store.append_audit(
                "inference_allowed" if verdict.allowed else "inference_blocked",
                actor="policy",
                subject_type="model",
                subject_id=entry.label,
                message=verdict.reason or f"{purpose} allowed",
                data={
                    "provider": entry.provider,
                    "model": entry.model,
                    "cost_class": entry.cost_class,
                    "purpose": purpose,
                    "decision": verdict.decision.value,
                },
            )
        if not verdict.allowed:
            raise ProviderUnavailable(verdict.reason)
        return verdict

    def status(self) -> dict[str, Any]:
        return {
            "paid_inference_authorized": self.config.paid_inference_authorized,
            "default_state": "PAID_INFERENCE_DISABLED"
            if not self.config.paid_inference_authorized
            else "PAID_INFERENCE_AUTHORIZED",
            "authorized_providers": list(self.config.authorized_providers),
            "local_inference": "disabled",
            "unknown_cost": "blocked",
        }


def capability_requirements(role: str) -> dict[str, Any]:
    """What each role needs from a model."""
    if role == "implementer":
        return {"require_tools": True, "require_streaming": False, "min_context": 8000}
    if role == "reviewer":
        return {"require_tools": False, "require_streaming": False, "min_context": 8000}
    return {"require_tools": False, "require_streaming": False, "min_context": 4000}


def select_model(
    registry: ModelRegistry,
    policy: ZeroSpendPolicy,
    role: str,
    *,
    now: float | None = None,
) -> ModelEntry:
    """Deterministically pick the first eligible model for a role."""
    needs = capability_requirements(role)
    candidates = registry.eligible(policy=policy, now=now, **needs)
    if not candidates:
        available = ", ".join(entry.label for entry in registry.entries()) or "none"
        raise ProviderUnavailable(
            f"no eligible free hosted model for the {role} role "
            f"(registered: {available}); paid and local inference stay disabled"
        )
    return candidates[0]


def local_provider_names() -> Sequence[str]:
    return tuple(sorted(LOCAL_PROVIDER_NAMES))


__all__ = [
    "COST_FREE",
    "COST_PAID",
    "COST_UNKNOWN",
    "CostDecision",
    "CostVerdict",
    "ModelEntry",
    "ModelRegistry",
    "ProviderUnavailable",
    "ZeroSpendPolicy",
    "capability_requirements",
    "local_provider_names",
    "select_model",
]
