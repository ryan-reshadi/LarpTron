"""Deterministic fake worker for lifecycle tests.

It never touches the filesystem or starts a process. Everything is derived
from the task metadata under ``metadata["fake"]`` so a test can describe an
outcome instead of sleeping for it.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Mapping

from ultron.workers.base import (
    EventSink,
    FileChange,
    ResultNotReady,
    TaskNotFound,
    TaskSpec,
    TaskStatus,
    TaskWorker,
    TestReport,
    WorkerBusy,
    WorkerError,
    WorkerEvent,
    WorkerResult,
    WorkerStatus,
)

logger = logging.getLogger(__name__)

@dataclass
class _Job:
    spec: TaskSpec
    cfg: dict[str, Any]
    status: TaskStatus = TaskStatus.RUNNING
    progress: float = 0.0
    message: str = "running"
    result: WorkerResult | None = None
    error: str | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class FakeWorker(TaskWorker):
    """A provider that simulates coding work without side effects."""

    provider_id = "fake"
    display_name = "Fake worker (no filesystem, no shell)"

    def __init__(
        self,
        *,
        step_delay: float = 0.0,
        gate: threading.Event | None = None,
        join_timeout: float = 2.0,
        max_jobs: int = 256,
    ) -> None:
        self.step_delay = max(0.0, float(step_delay))
        # Tests hold this to keep a job "running" until they release it.
        self.gate = gate
        self.join_timeout = max(0.05, float(join_timeout))
        # Finished jobs are pruned so a long-lived process does not grow
        # without bound. The manager stores the durable result separately.
        self.max_jobs = max(1, int(max_jobs))
        self._jobs: dict[str, _Job] = {}
        self._lock = threading.RLock()
        self._closing = False

    # -- TaskWorker -----------------------------------------------------
    def available(self) -> bool:
        return not self._closing

    def submit(self, task: TaskSpec, on_event: EventSink | None = None) -> str:
        if self._closing:
            raise WorkerError("fake worker is closed")
        worker_task_id = f"fake-{task.id}"
        cfg = _settings(task.metadata)
        with self._lock:
            existing = self._jobs.get(worker_task_id)
            if existing is not None and existing.status not in _TERMINAL:
                raise WorkerBusy(f"task {task.id} is already running")
            job = _Job(spec=task, cfg=cfg)
            self._jobs[worker_task_id] = job
            thread = threading.Thread(
                target=self._run,
                args=(job, on_event),
                name=f"fake-worker-{task.id}",
                daemon=True,
            )
            job.thread = thread
            thread.start()
        self._emit(on_event, "running", job, "fake worker accepted the task")
        return worker_task_id

    def status(self, worker_task_id: str) -> WorkerStatus:
        with self._lock:
            job = self._jobs.get(worker_task_id)
            if job is None:
                raise TaskNotFound(f"unknown fake task {worker_task_id}")
            return WorkerStatus(
                state=job.status,
                worker_task_id=worker_task_id,
                progress=job.progress,
                message=job.message,
                metadata={
                    "started_at": job.started_at,
                    "finished_at": job.finished_at,
                },
            )

    def result(self, worker_task_id: str) -> WorkerResult:
        with self._lock:
            job = self._jobs.get(worker_task_id)
            if job is None:
                raise TaskNotFound(f"unknown fake task {worker_task_id}")
            if job.status == TaskStatus.COMPLETED and job.result is not None:
                return job.result
            if job.status == TaskStatus.FAILED and job.result is not None:
                return job.result
        raise ResultNotReady(
            f"fake task {worker_task_id} has no result (state "
            f"{job.status.value})"
        )

    def cancel(self, worker_task_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(worker_task_id)
            if job is None:
                return False
            if job.status in _TERMINAL:
                return True
            job.cancel.set()
            thread = job.thread
        if thread is not None:
            thread.join(self.join_timeout)
        with self._lock:
            if job.status in _TERMINAL:
                return True
            if thread is None or not thread.is_alive():
                job.status = TaskStatus.CANCELLED
                job.message = "cancelled"
                job.finished_at = time.time()
                return True
        return job.cancel.is_set()

    def recover(
        self, worker_task_id: str | None, context: Mapping[str, Any]
    ) -> WorkerStatus | None:
        """Report a job this worker still holds in memory.

        The fake worker keeps no durable state. After a restart it cannot
        prove what happened, so it returns ``None`` and the manager keeps the
        task in reconciliation. A configured outcome is not evidence.
        """
        task_id = str(context.get("task_id") or "")
        worker_id = worker_task_id or (f"fake-{task_id}" if task_id else "")
        if not worker_id:
            return None
        with self._lock:
            job = self._jobs.get(worker_id)
            if job is None:
                return None
            return WorkerStatus(
                state=job.status,
                worker_task_id=worker_id,
                progress=job.progress,
                message=job.message,
                metadata={"recovered": True, "verified": True},
            )

    def close(self) -> None:
        self._closing = True
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            if job.status not in _TERMINAL:
                job.cancel.set()
        for job in jobs:
            if job.thread is not None:
                job.thread.join(self.join_timeout)

    # -- bookkeeping ----------------------------------------------------
    @property
    def job_count(self) -> int:
        with self._lock:
            return len(self._jobs)

    def prune_jobs(self, keep: int | None = None) -> int:
        """Drop the oldest finished jobs beyond ``keep``. Never drops active ones."""
        limit = self.max_jobs if keep is None else max(1, int(keep))
        removed = 0
        with self._lock:
            if len(self._jobs) <= limit:
                return 0
            finished = sorted(
                (
                    (job.started_at, worker_id)
                    for worker_id, job in self._jobs.items()
                    if job.status in _TERMINAL
                ),
                key=lambda item: item[0],
            )
            excess = len(self._jobs) - limit
            for _started, worker_id in finished[:excess]:
                self._jobs.pop(worker_id, None)
                removed += 1
        return removed

    # -- simulation -----------------------------------------------------
    def _run(self, job: _Job, on_event: EventSink | None) -> None:
        steps = _steps(job.cfg)
        delay = float(job.cfg.get("step_delay", self.step_delay))
        outcome = str(job.cfg.get("outcome", "success")).lower()
        fail_at = _index(job.cfg.get("fail_at"), len(steps), len(steps) - 1)
        interrupt_at = _index(
            job.cfg.get("interrupt_at"), len(steps), len(steps) - 1
        )
        if self.gate is not None and outcome == "success":
            # A held gate blocks the first step so a test can observe RUNNING.
            while not self.gate.wait(0.05):
                if job.cancel.is_set():
                    self._stop(job, TaskStatus.CANCELLED, on_event)
                    return
                if self._closing:
                    self._stop(job, TaskStatus.INTERRUPTED, on_event)
                    return
        for index, progress in enumerate(steps):
            if job.cancel.wait(delay):
                self._stop(job, TaskStatus.CANCELLED, on_event)
                return
            if self._closing:
                self._stop(job, TaskStatus.INTERRUPTED, on_event)
                return
            if outcome == "interrupt" and index >= interrupt_at:
                self._stop(job, TaskStatus.INTERRUPTED, on_event)
                return
            if outcome == "cancel":
                self._stop(job, TaskStatus.CANCELLED, on_event)
                return
            if outcome == "failure" and index >= fail_at:
                self._fail(job, on_event)
                return
            with self._lock:
                job.progress = float(progress)
                job.message = f"step {index + 1} of {len(steps)}"
            self._emit(
                on_event,
                "progress",
                job,
                job.message,
                data={"progress": float(progress)},
            )
        with self._lock:
            job.status = TaskStatus.COMPLETED
            job.progress = 100.0
            job.message = "completed"
            job.finished_at = time.time()
            job.result = _result_for(job)
        self._emit(on_event, "completed", job, "fake worker completed the task")
        self.prune_jobs()

    def _fail(self, job: _Job, on_event: EventSink | None) -> None:
        error = str(job.cfg.get("error") or "simulated failure")
        with self._lock:
            job.status = TaskStatus.FAILED
            job.message = error
            job.error = error
            job.finished_at = time.time()
            job.result = _result_for(job, error=error)
        self._emit(on_event, "failed", job, error, data={"error": error})
        self.prune_jobs()

    def _stop(
        self, job: _Job, state: TaskStatus, on_event: EventSink | None
    ) -> None:
        with self._lock:
            if job.status in _TERMINAL:
                return
            job.status = state
            job.message = state.value
            job.finished_at = time.time()
        self._emit(on_event, state.value, job, f"fake worker {state.value}")
        self.prune_jobs()

    @staticmethod
    def _emit(
        on_event: EventSink | None,
        kind: str,
        job: _Job,
        message: str,
        *,
        data: dict[str, Any] | None = None,
    ) -> None:
        if on_event is None:
            return
        try:
            on_event(
                WorkerEvent(
                    kind=kind,
                    message=message,
                    progress=job.progress,
                    data={"worker_task_id": f"fake-{job.spec.id}", **(data or {})},
                )
            )
        except Exception:  # noqa: BLE001 - a closed manager must not kill work
            logger.debug("fake worker event sink failed", exc_info=True)


_TERMINAL = frozenset(
    {
        TaskStatus.COMPLETED,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
        TaskStatus.INTERRUPTED,
    }
)


def _settings(metadata: Mapping[str, Any]) -> dict[str, Any]:
    raw = metadata.get("fake") if isinstance(metadata, Mapping) else None
    return dict(raw) if isinstance(raw, Mapping) else {}


def _steps(cfg: Mapping[str, Any]) -> list[float]:
    raw = cfg.get("steps")
    if not isinstance(raw, (list, tuple)) or not raw:
        return [10.0, 40.0, 70.0, 100.0]
    values = []
    for item in raw:
        try:
            values.append(max(0.0, min(100.0, float(item))))
        except (TypeError, ValueError):
            continue
    return values or [100.0]


def _index(raw: Any, length: int, default: int) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(0, min(length - 1, value))


def _result_for(job: _Job, *, error: str | None = None) -> WorkerResult:
    cfg = job.cfg
    files = []
    for item in cfg.get("files") or []:
        if not isinstance(item, Mapping):
            continue
        path = str(item.get("path") or "").strip()
        if not path:
            continue
        files.append(
            FileChange(
                path=path,
                change_type=str(item.get("change_type") or "modified"),
                additions=int(item.get("additions") or 0),
                deletions=int(item.get("deletions") or 0),
            )
        )
    tests = []
    for item in cfg.get("tests") or []:
        if not isinstance(item, Mapping):
            continue
        tests.append(
            TestReport(
                command=str(item.get("command") or ""),
                passed=item.get("passed"),
                summary=str(item.get("summary") or ""),
                output=str(item.get("output") or "")[:4000],
            )
        )
    artifacts = []
    for item in cfg.get("artifacts") or []:
        if isinstance(item, Mapping):
            artifacts.append(dict(item))
    summary = str(cfg.get("summary") or "Fake worker completed its task.")
    diff = cfg.get("diff")
    if diff is None and files:
        diff = _synthetic_diff(files, summary)
    return WorkerResult(
        summary=summary,
        files_changed=files,
        diff=str(diff) if diff is not None else None,
        tests=tests,
        artifacts=artifacts,
        warnings=[str(w) for w in cfg.get("warnings") or []],
        error=error,
        metadata={"provider": "fake", "simulated": True},
    )


def _synthetic_diff(files: list[FileChange], summary: str) -> str:
    """A small unified diff. No file is read or written."""
    digest = hashlib.sha256(summary.encode("utf-8")).hexdigest()[:8]
    lines = [f"# synthetic change {digest}", "--- a/example.py", "+++ b/example.py"]
    for change in files:
        lines.append(f"# {change.change_type}: {change.path}")
    lines.append(f"+# fake worker change set {digest}")
    return "\n".join(lines) + "\n"


__all__ = ["FakeWorker"]
