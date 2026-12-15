"""Benchmark the local text-interpretation workflow against Magnitude.

Runs six sequential utterances through the real local provider and applies each
validated result to a temporary OpenUltron store. Prints one JSON report with
schema compliance, semantic correctness, duplicate/invented operations, token
usage, a per-component prompt-token breakdown and latency. Requires Magnitude
running on loopback with the configured model available.

Usage:
    python scripts/benchmark_local_interpretation.py
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from ultron.orchestrator import Orchestrator  # noqa: E402
from ultron.orchestrator.config import OrchestratorConfig  # noqa: E402
from ultron.orchestrator.local_interpretation import (  # noqa: E402
    render_interpretation_prompt,
)
from ultron.orchestrator.local_provider import MagnitudeProvider  # noqa: E402
from ultron.orchestrator.local_schema import (  # noqa: E402
    ALLOWED_DOMAIN_SCHEMA,
    load_prompt_template,
)

CASES = [
    {
        "utterance": (
            "Create a task to finish the dashboard by 2026-12-20 at 2 PM"
        ),
        "expect": "create_one_work_item_titled_finish_the_dashboard",
        "expect_operations": ["create_work_item"],
        "expect_created_work_items": 1,
        "expect_outcome": "applied",
    },
    {
        "utterance": "Make it high priority",
        "expect": "update_same_work_item_priority_90",
        "expect_operations": ["update_work_item"],
        "expect_created_work_items": 0,
        "expect_outcome": "applied",
    },
    {
        "utterance": "Create a separate task to update the documentation",
        "expect": "create_second_work_item_first_unchanged",
        "expect_operations": ["create_work_item"],
        "expect_created_work_items": 1,
        "expect_outcome": "applied",
    },
    {
        "utterance": "Remove the deadline from the dashboard task",
        "expect": "update_first_work_item_due_at_empty",
        "expect_operations": ["update_work_item"],
        "expect_created_work_items": 0,
        "expect_outcome": "applied",
    },
    {
        "utterance": "Cancel the update the documentation task",
        "expect": "cancel_second_work_item",
        "expect_operations": ["cancel_work_item"],
        "expect_created_work_items": 0,
        "expect_outcome": "applied",
    },
    {
        "utterance": "Thanks, that's all for now.",
        "expect": "answer_no_mutation",
        "expect_operations": [],
        "expect_created_work_items": 0,
        "expect_outcome": "answered",
    },
]


def check_case(
    index: int, before: list[dict[str, object]], after: list[dict[str, object]]
) -> tuple[bool, str]:
    if index == 0:
        ok = (
            len(after) == 1
            and "dashboard" in str(after[0]["title"]).lower()
            and bool(after[0]["due_at"])
        )
        return ok, f"work_items={len(after)}"
    if index == 1:
        ok = (
            len(before) == 1
            and len(after) == 1
            and after[0]["work_item_id"] == before[0]["work_item_id"]
            and after[0]["priority"] == 90
        )
        return ok, f"priority={after[0]['priority'] if len(after) == 1 else None}"
    if index == 2:
        ok = (
            len(before) == 1
            and len(after) == 2
            and after[0] == before[0]
            and "documentation" in str(after[1]["title"]).lower()
        )
        return ok, f"work_items={len(after)}"
    if index == 3:
        ok = (
            len(before) == 2
            and len(after) == 2
            and after[0]["work_item_id"] == before[0]["work_item_id"]
            and after[0]["due_at"] == ""
        )
        return ok, f"due_at={after[0]['due_at'] if len(after) == 2 else None!r}"
    if index == 4:
        ok = (
            len(before) == 2
            and len(after) == 2
            and after[1]["state"] == "cancelled"
            and after[0]["state"] != "cancelled"
        )
        return ok, f"states={[item['state'] for item in after]}"
    ok = after == before
    return ok, f"work_items={len(after)}"


def check_operations(
    index: int,
    operations: list[str],
    before: list[dict[str, object]],
    after: list[dict[str, object]],
) -> tuple[bool, bool, list[str]]:
    """Detect duplicate or invented operations against the case expectation.

    Duplicate: the same operation name appears more than once in one response,
    or more work items are created than the utterance asks for.
    Invented: an operation is reported that the utterance did not ask for, or
    the store changes when the utterance asks for no change.
    """
    case = CASES[index]
    expected = list(case["expect_operations"])
    expected_created = int(case["expect_created_work_items"])
    created = len(after) - len(before)
    issues: list[str] = []

    duplicate = False
    duplicate_names: set[str] = set()
    seen: set[str] = set()
    for name in operations:
        if name in seen:
            duplicate = True
            duplicate_names.add(name)
            issues.append(f"duplicate operation {name}")
        seen.add(name)
    if created > expected_created:
        if expected_created > 0:
            duplicate = True
            issues.append(
                f"created {created} work items, expected {expected_created}"
            )
        else:
            issues.append(
                f"created {created} work items, expected none"
            )

    invented = False
    extra = [name for name in operations if name not in expected]
    for name in extra:
        invented = True
        issues.append(f"invented operation {name}")
    expected_counts = {name: expected.count(name) for name in set(expected)}
    for name in set(operations):
        if name in duplicate_names:
            continue
        if name in expected_counts and operations.count(name) > expected_counts[name]:
            invented = True
            issues.append(
                f"extra {name}: {operations.count(name)}, "
                f"expected {expected_counts[name]}"
            )
    if expected_created == 0 and created > 0:
        invented = True
    if not expected and after != before:
        invented = True
        issues.append("store changed for a no-op utterance")
    return duplicate, invented, issues


def token_breakdown(
    floor: dict[str, object], case_prompt_tokens: int
) -> tuple[dict[str, int], bool]:
    """Split one prompt into template, schema, context/utterance and history.

    The floor is template plus domain schema only. Runtime date/time lives in
    the per-case context, so the context count is the prompt tokens above the
    floor. The parts always sum to the case total; ``valid`` is false when the
    case prompt is smaller than the static floor.
    """
    template_tokens = int(floor["template_tokens"])
    schema_tokens = int(floor["domain_schema_tokens"])
    context_tokens = case_prompt_tokens - template_tokens - schema_tokens
    breakdown = {
        "template": template_tokens,
        "domain_schema": schema_tokens,
        "conversation_context_and_utterance": context_tokens,
        "conversation_history": 0,
        "total": case_prompt_tokens,
    }
    parts = (
        breakdown["template"]
        + breakdown["domain_schema"]
        + breakdown["conversation_context_and_utterance"]
        + breakdown["conversation_history"]
    )
    return breakdown, context_tokens >= 0 and parts == case_prompt_tokens


def summarize_results(results: list[dict[str, object]]) -> dict[str, object]:
    """Compute compliance counts, operation issues and the report ok flag."""
    total_cases = len(results)
    schema_ok = sum(1 for item in results if item.get("schema_valid"))
    semantic_ok = sum(1 for item in results if item.get("semantic_correct"))
    bad_operations = 0
    for item in results:
        if item.get("duplicate_operation") or item.get("invented_operation"):
            issues = item.get("operation_issues") or []
            bad_operations += max(1, len(issues))
    split_valid = True
    for item in results:
        breakdown = item.get("prompt_tokens_breakdown") or {}
        values = {
            key: int(breakdown.get(key, 0) or 0)
            for key in (
                "template",
                "domain_schema",
                "conversation_context_and_utterance",
                "conversation_history",
                "total",
            )
        }
        parts = (
            values["template"]
            + values["domain_schema"]
            + values["conversation_context_and_utterance"]
            + values["conversation_history"]
        )
        if (
            values["conversation_context_and_utterance"] < 0
            or values["template"] < 0
            or values["domain_schema"] < 0
            or values["conversation_history"] < 0
            or parts != values["total"]
        ):
            split_valid = False
    return {
        "ok": total_cases > 0
        and schema_ok == total_cases
        and semantic_ok == total_cases
        and bad_operations == 0
        and split_valid,
        "schema_compliance": f"{schema_ok}/{total_cases}",
        "semantic_correct": f"{semantic_ok}/{total_cases}",
        "duplicate_or_invented_operations": bad_operations,
        "token_split_valid": split_valid,
    }


class _BaselineContext:
    """Empty context used only to measure the static template and schema floor."""

    current_datetime = ""
    timezone = ""

    def render_active(self) -> str:
        return ""

    def render_recent(self) -> str:
        return ""

    def render_pending(self) -> str:
        return ""

    def render_relevant(self) -> str:
        return ""

    def render_recent_messages(self) -> str:
        return ""

    def render_recent_completions(self) -> str:
        return ""


def floor_prompt() -> str:
    """Render the static template plus schema with an empty baseline context."""
    template = load_prompt_template()
    return render_interpretation_prompt(
        template,
        context=_BaselineContext(),
        utterance="",
        schema=ALLOWED_DOMAIN_SCHEMA,
    )


def measure_prompt_floor(provider: MagnitudeProvider) -> dict[str, object]:
    """Measure template and schema tokens with Magnitude's own tokenizer.

    The baseline context is empty, so the template count excludes the runtime
    date/time and the context count includes it.
    """
    template = load_prompt_template()
    context = _BaselineContext()
    template_prompt = render_interpretation_prompt(
        template, context=context, utterance="", schema=""
    )
    baseline_floor_prompt = floor_prompt()

    def prompt_tokens(prompt: str) -> int:
        completion = provider.complete(
            [{"role": "user", "content": prompt}],
            temperature=0.0,
            max_tokens=4,
            timeout=max(provider.timeout, 60.0),
            reasoning_effort=provider.reasoning_effort,
        )
        return int(completion.usage.get("prompt_tokens") or 0)

    template_tokens = prompt_tokens(template_prompt)
    floor_tokens = prompt_tokens(baseline_floor_prompt)
    return {
        "method": (
            "Magnitude usage.prompt_tokens for the rendered template with empty "
            "schema/context/date/time/utterance, and for template plus domain "
            "schema; runtime date/time is counted in per-case context"
        ),
        "template_tokens": template_tokens,
        "domain_schema_tokens": floor_tokens - template_tokens,
        "template_plus_domain_schema_tokens": floor_tokens,
        "template_chars": len(template),
        "domain_schema_chars": len(ALLOWED_DOMAIN_SCHEMA),
    }


BENCHMARK_DRAIN_LANES = ("interactive",)
BENCHMARK_DRAIN_LIMIT = 20


def drain_interpretation(orchestrator) -> None:
    """Drain interactive interpretation jobs only; never execute Agent Run lanes."""
    orchestrator.scheduler.drain(
        lanes=list(BENCHMARK_DRAIN_LANES), limit=BENCHMARK_DRAIN_LIMIT
    )


def _init_git_project(path: Path) -> Path:
    """Create a tiny real Git project so runnable Work Items follow path policy."""
    git = shutil.which("git")
    if not git:
        raise RuntimeError("git is required for the benchmark project fixture")
    path.mkdir(parents=True, exist_ok=True)

    def _git(*args: str) -> None:
        subprocess.run(
            [git, *args],
            cwd=path,
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )

    _git("init", "-q", "-b", "main")
    _git("config", "user.name", "OpenUltron Benchmark")
    _git("config", "user.email", "benchmark@example.invalid")
    _git("config", "commit.gpgsign", "false")
    (path / "README.md").write_text("benchmark project\n", encoding="utf-8")
    _git("add", "-A")
    _git("commit", "-q", "-m", "initial")
    return path.resolve()


def main() -> int:
    config = OrchestratorConfig.from_env()
    config.local_timeout = max(config.local_timeout, 120.0)
    config.local_model_check_ttl = 0.0
    config.validate()
    provider = MagnitudeProvider(
        base_url=config.magnitude_base_url,
        model=config.local_model,
        temperature=config.local_temperature,
        max_tokens=config.local_max_tokens,
        timeout=config.local_timeout,
        reasoning_effort=config.local_reasoning_effort,
        model_check_ttl=0.0,
    )
    health = provider.health(timeout=3.0)
    if not health.get("available") or not health.get("model_available"):
        print(json.dumps({"ok": False, "health": health}, indent=2))
        provider.close()
        return 2
    provider.close()
    calibration_provider = MagnitudeProvider(
        base_url=config.magnitude_base_url,
        model=config.local_model,
        temperature=config.local_temperature,
        max_tokens=4,
        timeout=max(config.local_timeout, 120.0),
        reasoning_effort=config.local_reasoning_effort,
        model_check_ttl=0.0,
    )
    try:
        floor = measure_prompt_floor(calibration_provider)
    finally:
        calibration_provider.close()
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        project = _init_git_project(home / "project")
        env = {
            "ULTRON_HOME": str(home),
            "ULTRON_PROJECT_ROOT": str(project),
            "ULTRON_LOCAL_PROVIDER": "magnitude",
            "ULTRON_MAGNITUDE_BASE_URL": config.magnitude_base_url,
            "ULTRON_LOCAL_MODEL_ID": config.local_model,
            "ULTRON_LOCAL_TIMEOUT": str(config.local_timeout),
            "ULTRON_LOCAL_MODEL_CHECK_TTL": "0",
            "ULTRON_LOCAL_REASONING_EFFORT": config.local_reasoning_effort,
            "ULTRON_LOCAL_COMPACT_CONTEXT": "1",
            "ULTRON_ORCHESTRATOR_RUNTIME": "none",
        }
        bench_config = OrchestratorConfig.from_env(env)
        orchestrator = Orchestrator(bench_config)
        try:
            warm_provider = getattr(orchestrator, "local_provider", None)
            if warm_provider is not None:
                warm_prompt = floor_prompt()
                for _ in range(2):
                    try:
                        warm_provider.complete(
                            [{"role": "user", "content": warm_prompt}],
                            temperature=bench_config.local_temperature,
                            max_tokens=4,
                            timeout=max(bench_config.local_timeout, 60.0),
                            reasoning_effort=bench_config.local_reasoning_effort,
                        )
                    except Exception:  # noqa: BLE001 - warm-up is best effort
                        break
                time.sleep(0.5)
            conversation_id = orchestrator.start_conversation(
                "benchmark", project_path=str(project)
            )["conversation_id"]
            results = []
            for index, case in enumerate(CASES):
                before = [
                    item.to_dict()
                    for item in orchestrator.store.list_work_items(
                        conversation_id=conversation_id, limit=200
                    )
                ]
                orchestrator.say(conversation_id, case["utterance"])
                drain_interpretation(orchestrator)
                after = [
                    item.to_dict()
                    for item in orchestrator.store.list_work_items(
                        conversation_id=conversation_id, limit=200
                    )
                ]
                messages = orchestrator.store.list_messages(
                    conversation_id, limit=200
                )
                message_id = messages[-2].message_id if len(messages) >= 2 else ""
                outcome = [
                    event["data"]
                    for event in orchestrator.audit(limit=200)
                    if event["event_type"] == "local_interpretation_outcome"
                    and message_id
                    and event["subject_id"] == message_id
                ]
                data = outcome[-1] if outcome else {}
                parsed = data.get("outcome") in {
                    "applied",
                    "answered",
                    "clarification_required",
                }
                operations = data.get("operations") or []
                duplicate, invented, op_issues = check_operations(
                    index, operations, before, after
                )
                semantic, note = check_case(index, before, after)
                if data.get("outcome") != case.get("expect_outcome", "applied"):
                    semantic = False
                    note = f"{note}; outcome={data.get('outcome')!r}"
                usage = data.get("usage") or {}
                case_prompt_tokens = int(usage.get("prompt_tokens") or 0)
                breakdown, split_valid = token_breakdown(
                    floor, case_prompt_tokens
                )
                results.append(
                    {
                        "case": index + 1,
                        "utterance": case["utterance"],
                        "expected": case["expect"],
                        "outcome": data.get("outcome"),
                        "intent": data.get("intent"),
                        "operations": operations,
                        "duplicate_operation": duplicate,
                        "invented_operation": invented,
                        "operation_issues": op_issues,
                        "schema_valid": parsed,
                        "semantic_correct": semantic,
                        "note": note,
                        "elapsed": data.get("elapsed"),
                        "time_to_first_token": data.get("time_to_first_token"),
                        "usage": usage,
                        "prompt_chars": data.get("prompt_chars") or {},
                        "prompt_tokens_breakdown": breakdown,
                        "token_split_valid": split_valid,
                        "error": data.get("error") or "",
                    }
                )
            totals = [item["elapsed"] for item in results if item["elapsed"]]
            ttfts = [
                item["time_to_first_token"]
                for item in results
                if item["time_to_first_token"] is not None
            ]
            prompt_tokens = [
                int(item["usage"].get("prompt_tokens") or 0)
                for item in results
            ]
            avg_prompt_tokens = round(
                sum(prompt_tokens) / max(1, len(prompt_tokens)), 1
            )
            avg_context_tokens = round(
                avg_prompt_tokens
                - float(floor["template_tokens"])
                - float(floor["domain_schema_tokens"]),
                1,
            )
            summary = summarize_results(results)
            report = {
                "ok": summary["ok"],
                "model": bench_config.local_model,
                "base_url": bench_config.magnitude_base_url,
                "fixture": {
                    "project": "temporary git repository",
                    "drain_lanes": list(BENCHMARK_DRAIN_LANES),
                },
                "limitations": [
                    (
                        "The original six benchmark utterances were not available "
                        "in the repository; these six representative cases are "
                        "used instead."
                    )
                ],
                "cases": len(CASES),
                "schema_compliance": summary["schema_compliance"],
                "semantic_correct": summary["semantic_correct"],
                "duplicate_or_invented_operations": summary[
                    "duplicate_or_invented_operations"
                ],
                "token_split_valid": summary["token_split_valid"],
                "average_prompt_tokens": avg_prompt_tokens,
                "average_prompt_tokens_breakdown": {
                    "template": floor["template_tokens"],
                    "domain_schema": floor["domain_schema_tokens"],
                    "conversation_context_and_utterance": avg_context_tokens,
                    "conversation_history": 0,
                    "total": avg_prompt_tokens,
                },
                "prompt_floor_calibration": floor,
                "average_total_seconds": round(
                    sum(totals) / max(1, len(totals)), 3
                ),
                "average_time_to_first_token_seconds": round(
                    sum(ttfts) / max(1, len(ttfts)), 3
                ),
                "results": results,
            }
            print(json.dumps(report, indent=2))
            return 0 if report["ok"] else 1
        finally:
            orchestrator.close()


if __name__ == "__main__":
    raise SystemExit(main())
