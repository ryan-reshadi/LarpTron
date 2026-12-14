"""Execution identity and local process ownership.

A workspace is a place, not an owner. This module never treats a workspace
path, a command line argument, a lease file or a PID on its own as proof that a
process is a worker. Ownership comes from a provider-declared
:class:`ExecutionIdentity`: PID, process creation time and a unique execution
id, tied to the workspace.

The result is deliberately three-valued:

* ``True``  - every recorded field matches one live process;
* ``False`` - the process is provably gone, or its creation time shows the PID
  was reused;
* ``None``  - the evidence is missing, unreadable or contradictory. Callers
  must keep the execution state unknown and must not treat it as alive.

Boundary:

* The generic manager stores and checks the identity. It never inspects a
  command line.
* :class:`PsutilInspector` is the only OS-specific part. A remote provider
  that tracks identity server-side returns its own execution id and is not
  checked by this module.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from typing import Any, Mapping, Protocol, runtime_checkable

try:  # psutil is a project dependency; stay importable without it.
    import psutil  # type: ignore[import-untyped]
except Exception:  # noqa: BLE001 - optional at import time
    psutil = None  # type: ignore[assignment]


#: Creation times from Windows and Linux are stable to well under a second.
CREATE_TIME_TOLERANCE = 1.0


@dataclass(frozen=True)
class ExecutionIdentity:
    """What a provider says about the process or session that runs a task."""

    pid: int
    create_time: float
    execution_id: str
    workspace: str = ""
    provider: str = ""

    @classmethod
    def from_mapping(cls, value: Any) -> "ExecutionIdentity":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise ValueError("an execution identity must be an object")
        pid = value.get("pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            raise ValueError("an execution identity needs a positive integer pid")
        create_time = value.get("create_time")
        if (
            not isinstance(create_time, (int, float))
            or isinstance(create_time, bool)
            or not math.isfinite(float(create_time))
            or float(create_time) <= 0
        ):
            raise ValueError("an execution identity needs a creation time")
        execution_id = str(value.get("execution_id") or "").strip()
        if not execution_id:
            raise ValueError("an execution identity needs a unique execution id")
        workspace = str(value.get("workspace") or "").strip()
        if not workspace:
            # A local process that is not tied to a workspace cannot be an
            # owner of one. Remote providers return no local identity at all.
            raise ValueError("an execution identity needs a workspace")
        provider = str(value.get("provider") or "").strip()
        return cls(
            pid=int(pid),
            create_time=float(create_time),
            execution_id=execution_id,
            workspace=workspace,
            provider=provider,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "create_time": self.create_time,
            "execution_id": self.execution_id,
            "workspace": self.workspace,
            "provider": self.provider,
        }


@dataclass
class OwnerIdentity:
    """Who owns an execution, and the evidence for that conclusion."""

    pid: int | None = None
    create_time: float | None = None
    execution_id: str | None = None
    alive: bool | None = None
    source: str = "none"
    reason: str = ""
    workspace: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "create_time": self.create_time,
            "execution_id": self.execution_id,
            "alive": self.alive,
            "source": self.source,
            "reason": self.reason,
            "workspace": self.workspace,
        }


@runtime_checkable
class ProcessInspector(Protocol):
    """Read-only process facts. ``alive`` is True, False or None (unknown)."""

    def inspect(self, pid: int) -> tuple[bool | None, float | None]:
        ...


class PsutilInspector:
    """The only OS-specific piece: read one process's existence and birth time."""

    def inspect(self, pid: int) -> tuple[bool | None, float | None]:
        if psutil is None:
            return None, None
        try:
            process = psutil.Process(int(pid))
            return True, float(process.create_time())
        except psutil.NoSuchProcess:
            return False, None
        except Exception:  # noqa: BLE001 - access denied, zombie, race
            try:
                exists = bool(psutil.pid_exists(int(pid)))
            except Exception:  # noqa: BLE001
                return None, None
            return (None if exists else False), None


def _norm_workspace(value: Any) -> str:
    if not isinstance(value, (str, os.PathLike)):
        return ""
    text = str(value).strip().strip('"')
    if not text:
        return ""
    try:
        return os.path.normcase(os.path.abspath(os.path.expanduser(text)))
    except (OSError, ValueError):
        return os.path.normcase(text)


def identify_workspace_owner(
    workspace: str | os.PathLike[str] | None,
    *,
    identity: ExecutionIdentity | Mapping[str, Any] | None,
    inspector: ProcessInspector | None = None,
    lease_execution_id: str | None = None,
) -> OwnerIdentity:
    """Decide whether a declared execution still owns a workspace.

    There is no workspace-only or command-line-only path in this function. If
    the identity is missing or incomplete, the answer is unknown.
    """
    try:
        parsed = ExecutionIdentity.from_mapping(identity)
    except ValueError as exc:
        return OwnerIdentity(
            alive=None,
            source="identity",
            reason=str(exc),
            workspace=_norm_workspace(workspace) or None,
        )
    expected = _norm_workspace(workspace)
    recorded = _norm_workspace(parsed.workspace)
    base = OwnerIdentity(
        pid=parsed.pid,
        create_time=parsed.create_time,
        execution_id=parsed.execution_id,
        source="identity",
        workspace=expected or None,
    )
    if not expected:
        # The provider's own workspace claim cannot be the expected side of
        # the comparison. Without an independent workspace, this is unknown.
        base.alive = None
        base.reason = "no workspace was supplied for the ownership check"
        return base
    if recorded != expected:
        base.alive = None
        base.reason = "the execution identity belongs to another workspace"
        return base
    if lease_execution_id is not None:
        lease = str(lease_execution_id).strip()
        if not lease or lease != parsed.execution_id:
            base.alive = None
            base.reason = "the lease names a different execution"
            return base
    probe = inspector or PsutilInspector()
    alive, create_time = probe.inspect(parsed.pid)
    if alive is False:
        base.alive = False
        base.reason = "the process no longer exists"
        return base
    if alive is None:
        base.alive = None
        base.reason = "the process state cannot be read"
        return base
    if create_time is None:
        base.alive = None
        base.reason = "the process creation time cannot be read"
        return base
    if abs(float(create_time) - parsed.create_time) > CREATE_TIME_TOLERANCE:
        base.alive = False
        base.reason = "the pid was reused by another process"
        return base
    # A second read catches a process that exits during the check. If it is
    # gone or unreadable now, the answer is unknown, never alive.
    again_alive, again_time = probe.inspect(parsed.pid)
    if again_alive is not True or again_time is None:
        base.alive = None
        base.reason = "the process disappeared during the ownership check"
        return base
    if abs(float(again_time) - parsed.create_time) > CREATE_TIME_TOLERANCE:
        base.alive = None
        base.reason = "the process changed identity during the ownership check"
        return base
    base.alive = True
    base.create_time = float(create_time)
    base.reason = "the process identity matches the recorded execution"
    return base


__all__ = [
    "CREATE_TIME_TOLERANCE",
    "ExecutionIdentity",
    "OwnerIdentity",
    "ProcessInspector",
    "PsutilInspector",
    "identify_workspace_owner",
]
