"""Focused tests for the local interpretation benchmark checks."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "benchmark_local_interpretation.py"


def _load_benchmark():
    spec = importlib.util.spec_from_file_location("benchmark_local", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


benchmark = _load_benchmark()

TASK_A = {
    "task_id": "t1",
    "title": "finish the dashboard",
    "priority": 50,
    "due_at": "2026-12-20T14:00:00-05:00",
}
TASK_B = {"task_id": "t2", "title": "update the documentation", "priority": 50}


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


def test_baseline_context_has_no_runtime_date_or_time():
    context = benchmark._BaselineContext()
    assert context.current_datetime == ""
    assert context.timezone == ""


def test_duplicate_operation_is_flagged():
    duplicate, invented, issues = benchmark.check_operations(
        1, ["update_task", "update_task"], [TASK_A], [TASK_A]
    )
    assert duplicate is True
    assert invented is False
    assert any("duplicate operation update_task" in item for item in issues)


def test_extra_created_task_is_flagged_as_duplicate():
    duplicate, invented, issues = benchmark.check_operations(
        0, ["create_task"], [], [TASK_A, TASK_B]
    )
    assert duplicate is True
    assert invented is False
    assert any("created 2 tasks, expected 1" in item for item in issues)


def test_unrequested_operation_is_flagged_as_invented():
    duplicate, invented, issues = benchmark.check_operations(
        0, ["create_task", "update_task"], [], [TASK_A]
    )
    assert duplicate is False
    assert invented is True
    assert any("invented operation update_task" in item for item in issues)


def test_non_empty_noop_result_is_flagged_as_invented():
    duplicate, invented, issues = benchmark.check_operations(
        5, [], [TASK_A], [TASK_A, TASK_B]
    )
    assert duplicate is False
    assert invented is True
    assert any("store changed for a no-op utterance" in item for item in issues)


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
        _results_with_case(1, ["update_task", "update_task"], [TASK_A], [TASK_A]),
        _results_with_case(0, ["create_task"], [], [TASK_A, TASK_B]),
        _results_with_case(0, ["create_task", "update_task"], [], [TASK_A]),
        _results_with_case(5, [], [TASK_A], [TASK_A, TASK_B]),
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
