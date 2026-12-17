from types import SimpleNamespace

import pytest
from scripts.benchmark_remote_research import remote_completion

from ultron.orchestrator import question_research as qr
from ultron.orchestrator.config import OrchestratorConfig
from ultron.orchestrator.providers import ModelEntry, ModelRegistry, ZeroSpendPolicy
from ultron.orchestrator.runtime import RuntimeResult
from ultron.orchestrator.store import OrchestratorStore


@pytest.fixture
def supervisor(monkeypatch):
    store = OrchestratorStore(":memory:")
    catalog = [
        ModelEntry("host", "first", "free", tools=True),
        ModelEntry("host", "second", "free", tools=True),
        ModelEntry("host", "paid", "paid", tools=True),
    ]
    monkeypatch.setattr(qr.OpenCodeServer, "start", lambda self: None)
    try:
        yield SimpleNamespace(
            registry=ModelRegistry(catalog, store=store),
            policy=ZeroSpendPolicy(OrchestratorConfig()),
            runtime_factory=True,
        )
    finally:
        store.close()


def ask(supervisor):
    return qr.research(supervisor, "opencode", "system", "{}", qr.time.monotonic() + 5)


def test_earliest_backoff_survives_next_question(supervisor, monkeypatch):
    attempts = []

    def run(self, request, token):
        attempts.append(request.model)
        return RuntimeResult(
            ok=False,
            error="Free usage limit reached",
            retry_after_seconds=600 if request.model == "first" else 120,
        )

    monkeypatch.setattr(qr.OpenCodeRuntime, "run", run)
    for _ in range(2):
        with pytest.raises(qr.ResearchUnavailable, match="rate_limited") as err:
            ask(supervisor)
        assert 115 <= err.value.retry_after <= 120
    assert attempts == ["first", "second"]
    assert supervisor.registry.is_available(supervisor.registry.entries()[0])


def test_audit_names_actual_successful_model(supervisor, monkeypatch):
    def run(self, request, token):
        if request.model == "first":
            return RuntimeResult(ok=False, error="quota")
        return RuntimeResult(ok=True, text="null")

    monkeypatch.setattr(qr.OpenCodeRuntime, "run", run)
    assert ask(supervisor) == qr.ResearchReply("null", "host/second", 2)
    assert ask(supervisor) == qr.ResearchReply("null", "host/second", 1)


def test_probe_excludes_fallback_cache_missing_citations_and_slow_answers():
    reply = {"content": "Some text", "sources": [{"url": "https://example.org/data"}]}
    audit = dict(
        route="research",
        agent_model="host/model",
        outcome="answered",
        agent_outcome="verified",
        cache_hit=False,
    )
    assert remote_completion(reply, 9.9, audit)
    assert not remote_completion(reply, 10, audit)
    assert not remote_completion(dict(reply, sources=[]), 1, audit)
    for change in (
        {"cache_hit": True},
        {"route": "web"},
        {"agent_model": ""},
        {"agent_outcome": "rate_limited"},
        {"outcome": "partial_evidence"},
    ):
        assert not remote_completion(reply, 1, audit | change)
