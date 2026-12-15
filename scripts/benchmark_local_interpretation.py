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
from typing import Mapping
from urllib.parse import urlparse

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from ultron.orchestrator import Orchestrator  # noqa: E402
from ultron.orchestrator.config import (  # noqa: E402
    DEFAULT_LOCAL_MODEL_ID,
    OrchestratorConfig,
)
from ultron.orchestrator.local_interpretation import (  # noqa: E402
    render_interpretation_prompt,
)
from ultron.orchestrator.local_provider import MagnitudeProvider  # noqa: E402
from ultron.orchestrator.local_schema import (  # noqa: E402
    ALLOWED_DOMAIN_SCHEMA,
    load_prompt_template,
)

BENCHMARK_MODEL_ID = DEFAULT_LOCAL_MODEL_ID
BENCHMARK_DRAFTER_METHOD = "DFlash"
BENCHMARK_CONTEXT_TOKENS = 8192
BENCHMARK_TEMPLATE_MAX_TOKENS = 487
BENCHMARK_MAX_TOTAL_SECONDS = 5.0
BENCHMARK_MAX_TTFT_SECONDS = 2.0
BENCHMARK_REASONING_EFFORT = "none"


class BenchmarkPreflightError(RuntimeError):
    """The local Magnitude setup does not match the benchmark configuration."""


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


def check_targets(
    template_tokens: int | None,
    average_total_seconds: float | None,
    average_ttft_seconds: float | None,
) -> dict[str, object]:
    """Evaluate the benchmark's published token and latency targets."""
    template_ok = (
        template_tokens is not None
        and int(template_tokens) <= BENCHMARK_TEMPLATE_MAX_TOKENS
    )
    total_ok = (
        average_total_seconds is not None
        and float(average_total_seconds) < BENCHMARK_MAX_TOTAL_SECONDS
    )
    ttft_ok = (
        average_ttft_seconds is not None
        and float(average_ttft_seconds) < BENCHMARK_MAX_TTFT_SECONDS
    )
    return {
        "ok": template_ok and total_ok and ttft_ok,
        "template_tokens": {
            "value": template_tokens,
            "max": BENCHMARK_TEMPLATE_MAX_TOKENS,
            "ok": template_ok,
        },
        "average_total_seconds": {
            "value": average_total_seconds,
            "max": BENCHMARK_MAX_TOTAL_SECONDS,
            "ok": total_ok,
        },
        "average_time_to_first_token_seconds": {
            "value": average_ttft_seconds,
            "max": BENCHMARK_MAX_TTFT_SECONDS,
            "ok": ttft_ok,
        },
    }


def _magnitude_origin(base_url: str) -> str:
    parsed = urlparse(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise BenchmarkPreflightError(
            f"invalid ULTRON_MAGNITUDE_BASE_URL: {base_url!r}"
        )
    return f"{parsed.scheme}://{parsed.netloc}"


def _as_mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _tag(value: object) -> object:
    return _as_mapping(value).get("_tag")


def _rpc_call(
    client: httpx.Client,
    origin: str,
    acn_id: str,
    tag: str,
) -> object:
    body = (
        json.dumps(
            {
                "_tag": "Request",
                "id": "1001",
                "tag": tag,
                "payload": {},
                "headers": [],
            }
        )
        + "\n"
    )
    response = client.post(
        f"{origin}/rpc",
        content=body,
        headers={
            "Content-Type": "application/ndjson",
            "x-magnitude-acn-id": acn_id,
        },
    )
    response.raise_for_status()
    messages = [
        json.loads(line)
        for line in response.text.splitlines()
        if line.strip()
    ]
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        if message.get("_tag") == "Defect":
            defect = message.get("defect")
            raise BenchmarkPreflightError(
                f"Magnitude RPC {tag} failed: {json.dumps(defect, default=str)}"
            )
        if message.get("_tag") != "Exit":
            continue
        exit_value = message.get("exit")
        if not isinstance(exit_value, Mapping):
            break
        if exit_value.get("_tag") == "Success":
            return exit_value.get("value")
        cause = exit_value.get("cause")
        if isinstance(cause, Mapping) and cause.get("defect"):
            detail = cause["defect"]
        else:
            detail = json.dumps(cause, default=str)
        raise BenchmarkPreflightError(f"Magnitude RPC {tag} failed: {detail}")
    raise BenchmarkPreflightError(
        f"Magnitude RPC {tag} returned no successful Exit message"
    )


def fetch_magnitude_state(base_url: str, timeout: float = 30.0) -> dict[str, object]:
    """Read health, served model metadata and the model catalog from Magnitude."""
    origin = _magnitude_origin(base_url)
    with httpx.Client(timeout=timeout) as client:
        health_response = client.get(f"{origin}/health")
        health_response.raise_for_status()
        health = health_response.json()
        if not isinstance(health, Mapping):
            raise BenchmarkPreflightError("Magnitude /health returned invalid JSON")
        acn_id = str(health.get("id") or "").strip()
        if not acn_id:
            raise BenchmarkPreflightError(
                "Magnitude /health did not report an ACN id"
            )
        models_response = client.get(f"{base_url.rstrip('/')}/models")
        models_response.raise_for_status()
        models_payload = models_response.json()
        models = (
            models_payload.get("data")
            if isinstance(models_payload, Mapping)
            else None
        )
        if not isinstance(models, list):
            raise BenchmarkPreflightError(
                "Magnitude /models returned no model list"
            )
        catalog = _rpc_call(client, origin, acn_id, "GetModelCatalog")
        return {
            "acn_id": acn_id,
            "models": models,
            "catalog": catalog,
        }


def evaluate_preflight(
    config: OrchestratorConfig,
    magnitude_state: Mapping[str, object] | None,
) -> dict[str, object]:
    """Check the benchmark-required Magnitude model setup without changing it."""
    issues: list[str] = []
    observed: dict[str, object] = {}
    expected_model = BENCHMARK_MODEL_ID

    if str(config.local_provider).strip().lower() != "magnitude":
        issues.append(
            "local provider is not Magnitude; set ULTRON_LOCAL_PROVIDER=magnitude"
        )
    if not config.local_compact_context:
        issues.append(
            "compact context is disabled; set ULTRON_LOCAL_COMPACT_CONTEXT=1"
        )
    reasoning_effort = str(config.local_reasoning_effort).strip().lower()
    if reasoning_effort != BENCHMARK_REASONING_EFFORT:
        issues.append(
            "reasoning effort is "
            f"{config.local_reasoning_effort!r}; benchmark requires "
            f"ULTRON_LOCAL_REASONING_EFFORT={BENCHMARK_REASONING_EFFORT} "
            "(thinking must be off)"
        )
    if config.local_model != expected_model:
        issues.append(
            f"model is {config.local_model!r}; benchmark requires "
            f"ULTRON_LOCAL_MODEL_ID={expected_model}"
        )

    if magnitude_state is None:
        issues.append("Magnitude model configuration could not be read")
    else:
        observed["acn_id"] = magnitude_state.get("acn_id")
        models = magnitude_state.get("models") or []
        catalog = _as_mapping(magnitude_state.get("catalog"))

        model_entry: Mapping[str, object] | None = None
        if isinstance(models, list):
            for entry in models:
                if isinstance(entry, Mapping) and entry.get("id") == expected_model:
                    model_entry = entry
                    break
        if model_entry is None:
            issues.append(
                f"model {expected_model!r} is not available from Magnitude; "
                "install and load it"
            )
        else:
            context_length = model_entry.get("context_length")
            if context_length is None:
                top_provider = _as_mapping(model_entry.get("top_provider"))
                context_length = top_provider.get("context_length")
            observed["model_context_length"] = context_length
            if int(context_length or 0) != BENCHMARK_CONTEXT_TOKENS:
                issues.append(
                    f"Magnitude model context is {context_length}; benchmark "
                    f"requires {BENCHMARK_CONTEXT_TOKENS} tokens (set Magnitude "
                    "context to 8192)"
                )

        product: Mapping[str, object] | None = None
        catalog_models = catalog.get("models") or []
        if isinstance(catalog_models, list):
            for entry in catalog_models:
                candidate = _as_mapping(_as_mapping(entry).get("product"))
                if candidate.get("modelId") == expected_model:
                    product = candidate
                    break
        if product is None:
            issues.append(
                f"model {expected_model!r} is not in the Magnitude catalog"
            )
        else:
            drafter_choice = _as_mapping(product.get("drafterChoice"))
            drafter = _as_mapping(product.get("drafter"))
            method = _tag(_as_mapping(drafter.get("verdict")).get("method"))
            availability = _tag(drafter.get("availability"))
            serving = _as_mapping(product.get("servingState"))
            serving_method = _tag(serving.get("speculativeMethod"))
            served = _as_mapping(
                _as_mapping(serving.get("assessment")).get("served")
            )
            served_context = served.get("contextLength")
            context_choice = _as_mapping(product.get("contextChoice"))
            acquisition = _as_mapping(product.get("acquisitionState"))
            drafter_tag = _tag(drafter_choice)
            observed.update(
                {
                    "drafter_choice": drafter_choice,
                    "drafter_pending": product.get("drafterPending"),
                    "drafter_withheld": product.get("drafterWithheld"),
                    "drafter_method": method,
                    "drafter_availability": availability,
                    "serving_speculative_method": serving_method,
                    "context_choice": context_choice,
                    "served_context_length": served_context,
                    "residency": _tag(acquisition.get("residencyState")),
                }
            )
            drafter_off = drafter_tag in {None, "None"}
            if drafter_off:
                issues.append(
                    "DFlash drafter is off; enable Magnitude's DFlash drafter (Auto)"
                )
            if product.get("drafterWithheld"):
                issues.append(
                    "DFlash drafter is withheld by Magnitude; enable a supported "
                    "DFlash drafter"
                )
            if product.get("drafterPending"):
                issues.append(
                    "DFlash drafter is still pending/downloading; "
                    "wait for it to finish"
                )
            if not drafter_off:
                if (
                    method != BENCHMARK_DRAFTER_METHOD
                    or serving_method != BENCHMARK_DRAFTER_METHOD
                ):
                    issues.append(
                        f"Magnitude drafter is {method or 'missing'}; benchmark "
                        "requires DFlash (Auto) and served speculative method DFlash"
                    )
                if availability != "Present":
                    issues.append(
                        "DFlash drafter is not present on this computer "
                        f"(availability={availability}); download it"
                    )
            if (
                _tag(context_choice) != "Fixed"
                or int(context_choice.get("tokens") or 0)
                != BENCHMARK_CONTEXT_TOKENS
            ):
                issues.append(
                    f"Magnitude context choice is {context_choice}; benchmark "
                    "requires Fixed 8192 tokens"
                )
            if (
                served_context is not None
                and int(served_context) != BENCHMARK_CONTEXT_TOKENS
            ):
                issues.append(
                    f"Magnitude served context is {served_context}; benchmark "
                    f"requires {BENCHMARK_CONTEXT_TOKENS} tokens"
                )
            if _tag(acquisition) != "Installed":
                issues.append(
                    "model is not installed in Magnitude "
                    f"(acquisitionState={_tag(acquisition)})"
                )
            elif _tag(acquisition.get("residencyState")) != "Ready":
                issues.append(
                    "model is not loaded in Magnitude "
                    "(residencyState="
                    f"{_tag(acquisition.get('residencyState'))}); "
                    "load it and wait for Ready"
                )

    return {
        "ok": not issues,
        "issues": issues,
        "requirements": {
            "provider": "magnitude",
            "model": expected_model,
            "drafter": "DFlash (Auto)",
            "context_tokens": BENCHMARK_CONTEXT_TOKENS,
            "compact_context": True,
            "reasoning_effort": BENCHMARK_REASONING_EFFORT,
        },
        "observed": observed,
    }


def run_preflight(config: OrchestratorConfig) -> dict[str, object]:
    """Fetch Magnitude state and return the preflight report."""
    state: Mapping[str, object] | None = None
    fetch_error = ""
    try:
        state = fetch_magnitude_state(config.magnitude_base_url)
    except Exception as exc:  # noqa: BLE001 - report preflight failure explicitly
        fetch_error = f"{type(exc).__name__}: {exc}"
    report = evaluate_preflight(config, state)
    if fetch_error:
        issues = list(report.get("issues") or [])
        issues.append(
            f"Magnitude preflight request failed: {fetch_error}; "
            "cannot verify model, DFlash drafter or context 8192"
        )
        report["issues"] = issues
        report["ok"] = False
    return report


def warm_prompt_cache(
    provider: object,
    *,
    timeout: float,
    temperature: float,
    reasoning_effort: str,
) -> dict[str, object]:
    """Warm Magnitude's prompt cache and report any warm-up failure."""
    result: dict[str, object] = {
        "ok": False,
        "attempts": 0,
        "cache_hit": False,
        "error": "",
    }
    complete = getattr(provider, "complete", None)
    if complete is None:
        result["error"] = "local provider is not configured"
        return result
    warm_prompt = warm_prompt_text()
    for attempt in (1, 2):
        result["attempts"] = attempt
        try:
            completion = complete(
                [{"role": "user", "content": warm_prompt}],
                temperature=temperature,
                max_tokens=4,
                timeout=max(timeout, 60.0),
                reasoning_effort=reasoning_effort,
            )
        except Exception as exc:  # noqa: BLE001 - report the failed warm-up
            result["error"] = f"{type(exc).__name__}: {exc}"
            return result
        usage = getattr(completion, "usage", None) or {}
        details = (
            usage.get("prompt_tokens_details")
            if isinstance(usage, Mapping)
            else None
        )
        cached = details.get("cached_tokens") if isinstance(details, Mapping) else 0
        if attempt == 2 and int(cached or 0) > 0:
            result["cache_hit"] = True
            result["cached_tokens"] = int(cached or 0)
    if not result["cache_hit"]:
        result["error"] = "warm-up did not produce a prompt-cache hit (cached_tokens=0)"
        return result
    time.sleep(0.5)
    result["ok"] = True
    return result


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


class _WarmContext(_BaselineContext):
    """Default compact context values that share the full static prefix."""

    compact = True

    def render_active(self) -> str:
        return "none"

    def render_recent(self) -> str:
        return "none"

    def render_pending(self) -> str:
        return "none"

    def render_relevant(self) -> str:
        return "none"

    def render_recent_messages(self) -> str:
        return "(none)"

    def render_recent_completions(self) -> str:
        return "(none)"


def floor_prompt() -> str:
    """Render the static template plus schema with an empty baseline context."""
    template = load_prompt_template()
    return render_interpretation_prompt(
        template,
        context=_BaselineContext(),
        utterance="",
        schema=ALLOWED_DOMAIN_SCHEMA,
    )


WARM_UTTERANCE = "Warm the local prompt cache."


def warm_prompt_text() -> str:
    """Render a compact prompt with a non-empty dummy utterance.

    Magnitude only shares the full static prefix with a non-empty utterance;
    an empty utterance primes only part of the cache for the real cases.
    """
    template = load_prompt_template()
    return render_interpretation_prompt(
        template,
        context=_WarmContext(),
        utterance=WARM_UTTERANCE,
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
    preflight = run_preflight(config)
    if not preflight["ok"]:
        issues = preflight.get("issues") or []
        error = "benchmark preflight failed: " + "; ".join(
            str(issue) for issue in issues
        )
        print(
            json.dumps(
                {"ok": False, "error": error, "preflight": preflight},
                indent=2,
            )
        )
        return 2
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
            "ULTRON_LOCAL_COMPACT_CONTEXT": (
                "1" if config.local_compact_context else "0"
            ),
            "ULTRON_LOCAL_TEMPERATURE": str(config.local_temperature),
            "ULTRON_LOCAL_MAX_TOKENS": str(config.local_max_tokens),
            "ULTRON_ORCHESTRATOR_RUNTIME": "none",
        }
        bench_config = OrchestratorConfig.from_env(env)
        orchestrator = Orchestrator(bench_config)
        try:
            warmup = warm_prompt_cache(
                getattr(orchestrator, "local_provider", None),
                timeout=bench_config.local_timeout,
                temperature=bench_config.local_temperature,
                reasoning_effort=bench_config.local_reasoning_effort,
            )
            if not warmup["ok"]:
                error = f"prompt-cache warm-up failed: {warmup['error']}"
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "error": error,
                            "preflight": preflight,
                            "warmup": warmup,
                        },
                        indent=2,
                    )
                )
                return 1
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
            avg_total_seconds = (
                round(sum(totals) / len(totals), 3) if totals else None
            )
            avg_ttft_seconds = (
                round(sum(ttfts) / len(ttfts), 3) if ttfts else None
            )
            summary = summarize_results(results)
            targets = check_targets(
                int(floor["template_tokens"]),
                avg_total_seconds,
                avg_ttft_seconds,
            )
            report_ok = (
                bool(summary["ok"])
                and bool(targets["ok"])
                and bool(preflight["ok"])
                and bool(warmup["ok"])
            )
            report = {
                "ok": report_ok,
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
                "average_total_seconds": avg_total_seconds,
                "average_time_to_first_token_seconds": avg_ttft_seconds,
                "targets": targets,
                "preflight": preflight,
                "warmup": warmup,
                "results": results,
            }
            print(json.dumps(report, indent=2))
            return 0 if report["ok"] else 1
        finally:
            orchestrator.close()


if __name__ == "__main__":
    raise SystemExit(main())
