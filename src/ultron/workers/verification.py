"""Structured verification of a provider result.

A provider saying "completed" is a claim, not proof. This module checks that
the retrieved result carries structured evidence. It deliberately does **not**
treat a summary as evidence: a sentence such as "I definitely finished" is
always available and proves nothing.

The level implemented here is *structural*: the result contains a well-formed
file change set, unified diff, passed test report or content-addressed
artifact. That proves the provider returned a usable result. It does not prove
the task's requirements were met; that remains a human review decision.

The worker manager records this verdict on every completion and refuses a
review (and therefore an approval) for an unverified result.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

_SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")
_CHANGE_TYPES = frozenset({"added", "modified", "removed"})
_ABSENT = object()


@dataclass(frozen=True)
class Verification:
    """One verdict about one retrieved result."""

    verified: bool
    level: str = "none"
    checks: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "verified": self.verified,
            "level": self.level,
            "checks": list(self.checks),
            "reasons": list(self.reasons),
        }


def verify_result(
    result: Mapping[str, Any] | None,
    *,
    expected: str | None = None,
) -> Verification:
    """Check a stored result for structural evidence of completed work.

    ``expected`` may be ``"code"`` (a file change set, diff or passed tests) or
    ``"report"`` (a content-addressed artifact). ``None`` accepts any of them.
    A summary is recorded nowhere in this decision.
    """
    if not isinstance(result, Mapping) or not result:
        return Verification(
            False, reasons=("the provider returned no result",)
        )
    error = str(result.get("error") or "").strip()
    if error:
        return Verification(
            False, reasons=(f"the result reports an error: {error}",)
        )
    expected = (expected or "").strip().lower() or None
    if expected not in {None, "code", "report"}:
        return Verification(
            False, reasons=(f"unknown verification kind {expected!r}",)
        )

    checks: list[str] = []
    reasons: list[str] = []

    files = _verify_files(result, "files_changed")
    if files is _ABSENT:
        files = None
    elif isinstance(files, str):
        reasons.append(files)
        files = False
    elif files:
        checks.append("files_changed")

    diff = _verify_diff(result, "diff")
    if diff is _ABSENT:
        diff = None
    elif isinstance(diff, str):
        reasons.append(diff)
        diff = False
    elif diff:
        checks.append("diff")

    tests = _verify_tests(result, "tests")
    if tests is _ABSENT:
        tests = None
    elif isinstance(tests, str):
        reasons.append(tests)
        tests = False
    elif tests:
        checks.append("tests_passed")

    artifacts = _verify_artifacts(result, "artifacts")
    if artifacts is _ABSENT:
        artifacts = None
    elif isinstance(artifacts, str):
        reasons.append(artifacts)
        artifacts = False
    elif artifacts:
        checks.append("artifacts")

    code_checks = {"files_changed", "diff", "tests_passed"}
    report_checks = {"artifacts"}
    present = set(checks)
    if expected == "code":
        present &= code_checks
    elif expected == "report":
        present &= report_checks

    if not present and not reasons:
        reasons.append(
            "the result has no file change set, diff, passed test or "
            "content-addressed artifact; a summary is not evidence"
        )
    verified = bool(present) and not reasons
    return Verification(
        verified,
        level="structural" if verified else "none",
        checks=tuple(sorted(present)),
        reasons=tuple(reasons),
    )


def _verify_files(result: Mapping[str, Any], key: str) -> list[str] | None | str:
    """Return paths, None when absent, or a reason when malformed."""
    if key not in result or result.get(key) is None:
        return _ABSENT  # type: ignore[return-value]
    raw = result.get(key)
    if not isinstance(raw, (list, tuple)):
        return "files_changed must be a list"
    if not raw:
        return None
    paths: list[str] = []
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            return f"files_changed[{index}] is not an object"
        path = item.get("path")
        if not isinstance(path, str) or not path.strip():
            return f"files_changed[{index}] has no path"
        path = path.strip().replace("\\", "/")
        if path.startswith("/") or (len(path) > 1 and path[1] == ":"):
            return f"files_changed[{index}] path is absolute"
        if ".." in path.split("/"):
            return f"files_changed[{index}] path escapes the workspace"
        change = str(item.get("change_type") or "modified").strip().lower()
        if change not in _CHANGE_TYPES:
            return f"files_changed[{index}] has an invalid change type"
        for number in ("additions", "deletions"):
            value = item.get(number, 0)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                return f"files_changed[{index}] has an invalid {number} count"
        paths.append(path)
    return paths


def _verify_diff(result: Mapping[str, Any], key: str) -> bool | None | str:
    if key not in result or result.get(key) is None:
        return _ABSENT  # type: ignore[return-value]
    raw = result.get(key)
    if not isinstance(raw, str):
        return "diff must be text"
    if not raw.strip():
        return None
    lines = raw.splitlines()
    if not any(line.startswith("--- ") for line in lines):
        return "diff has no --- header"
    if not any(line.startswith("+++ ") for line in lines):
        return "diff has no +++ header"
    if not any(
        (line.startswith("+") and not line.startswith("+++ "))
        or (line.startswith("-") and not line.startswith("--- "))
        for line in lines
    ):
        return "diff has no changed line"
    return True


def _verify_tests(result: Mapping[str, Any], key: str) -> bool | None | str:
    if key not in result or result.get(key) is None:
        return _ABSENT  # type: ignore[return-value]
    raw = result.get(key)
    if not isinstance(raw, (list, tuple)):
        return "tests must be a list"
    if not raw:
        return None
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            return f"tests[{index}] is not an object"
        command = item.get("command")
        if not isinstance(command, str) or not command.strip():
            return f"tests[{index}] has no command"
        if item.get("passed") is not True:
            return f"tests[{index}] did not pass"
    return True


def _verify_artifacts(result: Mapping[str, Any], key: str) -> bool | None | str:
    if key not in result or result.get(key) is None:
        return _ABSENT  # type: ignore[return-value]
    raw = result.get(key)
    if not isinstance(raw, (list, tuple)):
        return "artifacts must be a list"
    if not raw:
        return None
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            return f"artifacts[{index}] is not an object"
        name = item.get("id") or item.get("path")
        if not isinstance(name, str) or not name.strip():
            return f"artifacts[{index}] has no id or path"
        digest = item.get("sha256")
        if not isinstance(digest, str) or not _SHA256.match(digest.strip()):
            return f"artifacts[{index}] has no valid sha256 digest"
    return True


__all__ = ["Verification", "verify_result"]
