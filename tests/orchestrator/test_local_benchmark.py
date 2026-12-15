"""Focused tests for the local interpretation benchmark checks."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "benchmark_local_interpretation.py"


def _load_benchmark():
    spec = importlib.util.spec_from_file_location("benchmark_local", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


benchmark = _load_benchmark()

ITEM_A = {
    "work_item_id": "w1",
    "title": "finish the dashboard",
    "priority": 50,
    "due_at": "2026-12-20T14:00:00-05:00",
}
ITEM_B = {
    "work_item_id": "w2",
    "title": "update the documentation",
    "priority": 50,
}


def _valid_result(index: int, floor: dict[str, int]) -> dict[str, object]:
    breakdown, split_valid = benchmark.token_breakdown(floor, 1180)
    return {
        "case": index + 1,
        "schema_valid": True,
        "semantic_correct": True,
        "duplicate_operation": False,
        "invented_operation": False,
        "operation_issues": [],
        "prompt_tokens_breakdown": breakdown,
        "token_split_valid": split_valid,
    }


FLOOR = {
    "template_tokens": 661,
    "domain_schema_tokens": 406,
    "template_plus_domain_schema_tokens": 1067,
}


def test_token_breakdown_puts_everything_above_floor_in_context():
    breakdown, valid = benchmark.token_breakdown(FLOOR, 1126)
    assert valid is True
    assert breakdown["template"] == 661
    assert breakdown["domain_schema"] == 406
    assert breakdown["conversation_context_and_utterance"] == 59
    assert breakdown["conversation_history"] == 0
    assert breakdown["total"] == 1126
    assert (
        breakdown["template"]
        + breakdown["domain_schema"]
        + breakdown["conversation_context_and_utterance"]
        + breakdown["conversation_history"]
        == breakdown["total"]
    )


def test_token_breakdown_flags_prompt_below_static_floor():
    breakdown, valid = benchmark.token_breakdown(FLOOR, 1066)
    assert valid is False
    assert breakdown["conversation_context_and_utterance"] == -1


def test_git_fixture_meets_runnable_project_policy(tmp_path: Path):
    from ultron.orchestrator.workspace import is_git_repository

    project = benchmark._init_git_project(tmp_path / "project")
    assert project == (tmp_path / "project").resolve()
    assert is_git_repository(str(project)) is True
    assert (project / "README.md").is_file()


def test_drain_interpretation_skips_planning_jobs(tmp_path: Path):
    from ultron.orchestrator.models import Lane
    from ultron.orchestrator.scheduler import MissionScheduler
    from ultron.orchestrator.store import OrchestratorStore

    store = OrchestratorStore(str(tmp_path / "bench.db"))
    try:
        interactive = store.enqueue(
            lane=Lane.INTERACTIVE.value, kind="interpret"
        )
        planning = store.enqueue(lane=Lane.PLANNING.value, kind="run_mission")
        scheduler = object.__new__(MissionScheduler)
        scheduler.store = store
        scheduler.worker_id = "bench-test"
        processed = []

        def fake_execute(item):
            processed.append((item.id, item.lane, item.kind))
            store.finish_queue_item(item.id, status="done")
            return {"status": "done"}

        scheduler._execute = fake_execute
        benchmark.drain_interpretation(SimpleNamespace(scheduler=scheduler))
        assert processed == [(interactive.id, "interactive", "interpret")]
        assert store.get_queue_item(interactive.id).status == "done"
        assert store.get_queue_item(planning.id).status == "queued"
    finally:
        store.close()


def test_baseline_context_has_no_runtime_date_or_time():
    context = benchmark._BaselineContext()
    assert context.current_datetime == ""
    assert context.timezone == ""
    assert context.render_recent_messages() == ""
    assert context.render_recent_completions() == ""


def test_duplicate_operation_is_flagged():
    duplicate, invented, issues = benchmark.check_operations(
        1, ["update_work_item", "update_work_item"], [ITEM_A], [ITEM_A]
    )
    assert duplicate is True
    assert invented is False
    assert any("duplicate operation update_work_item" in item for item in issues)


def test_extra_created_work_item_is_flagged_as_duplicate():
    duplicate, invented, issues = benchmark.check_operations(
        0, ["create_work_item"], [], [ITEM_A, ITEM_B]
    )
    assert duplicate is True
    assert invented is False
    assert any("created 2 work items, expected 1" in item for item in issues)


def test_unrequested_operation_is_flagged_as_invented():
    duplicate, invented, issues = benchmark.check_operations(
        0, ["create_work_item", "update_work_item"], [], [ITEM_A]
    )
    assert duplicate is False
    assert invented is True
    assert any("invented operation update_work_item" in item for item in issues)


def test_non_empty_noop_result_is_flagged_as_invented():
    duplicate, invented, issues = benchmark.check_operations(
        5, [], [ITEM_A], [ITEM_A, ITEM_B]
    )
    assert duplicate is False
    assert invented is True
    assert any("store changed for a no-op utterance" in item for item in issues)


def test_answered_case_without_mutation_is_correct():
    semantic, _ = benchmark.check_case(5, [ITEM_A], [ITEM_A])
    assert semantic is True
    duplicate, invented, issues = benchmark.check_operations(
        5, [], [ITEM_A], [ITEM_A]
    )
    assert duplicate is False
    assert invented is False
    assert issues == []


@pytest.mark.parametrize("index", [0, 1, 2, 3, 4])
def test_empty_results_fail_instead_of_crashing(index: int):
    semantic, note = benchmark.check_case(index, [], [])
    assert semantic is False
    assert note


def _results_with_case(
    index: int,
    operations: list[str],
    before: list[dict[str, object]],
    after: list[dict[str, object]],
) -> list[dict[str, object]]:
    results = [_valid_result(case, FLOOR) for case in range(len(benchmark.CASES))]
    result = results[index]
    duplicate, invented, issues = benchmark.check_operations(
        index, operations, before, after
    )
    semantic, _ = benchmark.check_case(index, before, after)
    result["operations"] = operations
    result["duplicate_operation"] = duplicate
    result["invented_operation"] = invented
    result["operation_issues"] = issues
    result["semantic_correct"] = semantic
    return results


def test_clean_results_pass_summary():
    results = [_valid_result(case, FLOOR) for case in range(len(benchmark.CASES))]
    summary = benchmark.summarize_results(results)
    assert summary["ok"] is True
    assert summary["duplicate_or_invented_operations"] == 0
    assert summary["token_split_valid"] is True


def test_crafted_duplicate_and_invented_results_fail_report_ok():
    crafted = [
        _results_with_case(
            1, ["update_work_item", "update_work_item"], [ITEM_A], [ITEM_A]
        ),
        _results_with_case(0, ["create_work_item"], [], [ITEM_A, ITEM_B]),
        _results_with_case(
            0, ["create_work_item", "update_work_item"], [], [ITEM_A]
        ),
        _results_with_case(5, [], [ITEM_A], [ITEM_A, ITEM_B]),
    ]
    for results in crafted:
        summary = benchmark.summarize_results(results)
        assert summary["ok"] is False
        assert summary["duplicate_or_invented_operations"] > 0


def test_inconsistent_token_split_fails_report_ok():
    results = [_valid_result(case, FLOOR) for case in range(len(benchmark.CASES))]
    results[0]["prompt_tokens_breakdown"] = {
        "template": 661,
        "domain_schema": 406,
        "conversation_context_and_utterance": 0,
        "conversation_history": 0,
        "total": 1180,
    }
    summary = benchmark.summarize_results(results)
    assert summary["token_split_valid"] is False
    assert summary["ok"] is False
