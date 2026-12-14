"""Central worker manager: assignment, dispatch, state and recovery.

The manager owns OpenUltron's task state. Providers only execute; they never
change a task row. Routine status reads are database reads, not model calls.

Lifecycle rules (Stage D2):

* An execution thread is tracked from dispatch until it really exits. A
  concurrency slot is released in that thread's ``finally`` block, never when
  a task merely becomes terminal, so a timed-out provider cannot be
  over-subscribed.
* A terminal state has exactly one authoritative event, committed in the
  same database transaction that changes the row. Provider terminal events
  are recorded through that same path.
* ``close()`` runs once. Concurrent callers wait for that run, every provider
  callback that already started is drained, and every execution thread is
  joined. If any of them outlives the shutdown budget, the store stays open
  and the work is reported as an orphan instead of closing the database
  underneath it. A clean shutdown releases the old lease so the next manager
  can reconcile a running task immediately.
* A provider's completion is a claim. The result must carry structural
  evidence (file changes, a diff, passed tests or a content-addressed
  artifact) before review; a summary alone can never queue an approval.
* Review creation is atomic for a task and never returns a phantom or an
  expired approval id. A stale reference is cleared and a new review can be
  requested.
* A task in ``reconciliation`` can be cancelled or resolved explicitly; the
  reason is written to the event history.
* A non-empty project path must be on the registered-project allowlist. That
  is a delegation guard, not OS-level isolation.
* Completed-task event history is capped by ``WorkerStore.prune_history``;
  task rows and results are never deleted.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
import uuid
from typing import Any, Callable, Mapping

from ultron.workers.base import (
    TERMINAL_STATUSES,
    DelegationDisabled,
    InvalidTransition,
    ResultNotReady,
    ReviewStatus,
    TaskNotFound,
    TaskSpec,
    TaskStatus,
    TaskWorker,
    UnknownProvider,
    WorkerBusy,
    WorkerError,
    WorkerEvent,
    WorkerShuttingDown,
)
from ultron.workers.channel import ProtocolClient
from ultron.workers.ownership import (
    ExecutionIdentity,
    OwnerIdentity,
    ProcessInspector,
    PsutilInspector,
    identify_workspace_owner,
)
from ultron.workers.projects import ProjectRegistry
from ultron.workers.registry import WorkerRegistry
from ultron.workers.store import TaskRecord, WorkerStore
from ultron.workers.verification import Verification, verify_result

logger = logging.getLogger(__name__)

DEFAULT_LEASE_TTL = 120.0
DEFAULT_TASK_TIMEOUT = 900.0
MAX_TITLE = 200
MAX_DESCRIPTION = 20000
#: Largest JSON-encoded metadata payload accepted for one task.
MAX_METADATA_BYTES = 64 * 1024
#: Deepest container nesting accepted in task metadata.
MAX_METADATA_DEPTH = 16
#: Most values (containers included) accepted in one metadata object.
MAX_METADATA_NODES = 2000
#: Longest metadata key, in characters.
MAX_METADATA_KEY = 128
#: Longest metadata string value, in characters. It is smaller than the
#: serialized cap so one value at this limit (plus JSON quoting) still fits
#: inside ``MAX_METADATA_BYTES``. Documented as 60 KiB.
MAX_METADATA_STRING = 60 * 1024
#: How long ``close()`` waits for execution threads before reporting an orphan.
DEFAULT_SHUTDOWN_TIMEOUT = 5.0

_TERMINAL_EVENT_KINDS = frozenset({"completed", "failed", "cancelled", "interrupted"})


class WorkerManager:
    """One manager per OpenUltron process. Safe to call from several threads."""

    def __init__(
        self,
        store: WorkerStore,
        registry: WorkerRegistry,
        *,
        max_concurrent: int = 1,
        instance_id: str | None = None,
        lease_ttl: float = DEFAULT_LEASE_TTL,
        default_timeout: float = DEFAULT_TASK_TIMEOUT,
        auto_recover: bool = True,
        approval_store_factory: Callable[[], Any] | None = None,
        policy_check: Callable[[str], bool] | None = None,
        project_registry: ProjectRegistry | None = None,
        shutdown_timeout: float = DEFAULT_SHUTDOWN_TIMEOUT,
        process_inspector: ProcessInspector | None = None,
    ) -> None:
        self.store = store
        self.registry = registry
        self.instance_id = instance_id or f"manager-{uuid.uuid4().hex[:10]}"
        self.max_concurrent = max(1, int(max_concurrent))
        self.lease_ttl = max(10.0, float(lease_ttl))
        self.default_timeout = max(1.0, float(default_timeout))
        self.shutdown_timeout = max(0.0, float(shutdown_timeout))
        self.projects = project_registry or ProjectRegistry.from_config()
        self._approval_factory = approval_store_factory
        self._policy_check = policy_check
        self._process_inspector = process_inspector or PsutilInspector()
        self._approvals: Any = None
        self._protocol: Any = None
        self._lock = threading.RLock()
        self._review_lock = threading.RLock()
        # Every live execution thread, by task id, and the tasks that hold a
        # concurrency slot. Both are cleared in the thread's own exit path.
        self._executions: dict[str, threading.Thread] = {}
        self._slots: set[str] = set()
        self._queued: list[str] = []
        self._worker_ids: dict[str, str] = {}
        self._timers: dict[str, threading.Timer] = {}
        self._heartbeats: dict[str, tuple[threading.Thread, threading.Event]] = {}
        self._closing = False
        self._closed = False
        # Threads that popped themselves out of ``_executions`` but are still
        # finishing their bookkeeping. close() must join them too, or the
        # store could close under them.
        self._finishing: set[threading.Thread] = set()
        self._shutdown_threads: list[threading.Thread] = []
        # Tasks that were active when shutdown began. Their leases are
        # released once no manager-owned work can still be running.
        self._shutdown_tasks: set[str] = set()
        self._orphans: list[str] = []
        # Timer callbacks are manager-owned threads too. close() waits for
        # any callback that is already running before it touches the store.
        self._timeouts_inflight = 0
        self._timeouts_done = threading.Event()
        self._timeouts_done.set()
        # Provider callbacks are manager-visible work too. A callback that
        # passed the closing check is drained before the store closes, and an
        # unfinished one keeps the store open.
        self._callbacks_inflight = 0
        self._callbacks_done = threading.Event()
        self._callbacks_done.set()
        # Tasks created by this manager and not submitted yet. Shutdown gives
        # them an explicit outcome instead of leaving them stranded.
        self._pending_created: set[str] = set()
        self._close_report: dict[str, Any] | None = None
        self._close_done = threading.Event()
        self.recovered: list[dict[str, Any]] = []
        if auto_recover:
            try:
                self.recover()
            except Exception:  # noqa: BLE001 - a boot must not fail on recovery
                logger.warning("worker recovery failed", exc_info=True)

    # -- task creation --------------------------------------------------
    def create_task(
        self,
        *,
        title: str,
        description: str = "",
        project_path: str = "",
        provider: str = "fake",
        priority: int = 0,
        metadata: Mapping[str, Any] | None = None,
        review_required: bool = True,
    ) -> dict[str, Any]:
        """Create a task. Rejected once shutdown has begun."""
        with self._lock:
            if self._closing:
                raise WorkerShuttingDown("worker manager is shutting down")
            return self._create_task_locked(
                title=title,
                description=description,
                project_path=project_path,
                provider=provider,
                priority=priority,
                metadata=metadata,
                review_required=review_required,
            )

    def _create_task_locked(
        self,
        *,
        title: str,
        description: str = "",
        project_path: str = "",
        provider: str = "fake",
        priority: int = 0,
        metadata: Mapping[str, Any] | None = None,
        review_required: bool = True,
    ) -> dict[str, Any]:
        if not self._delegation_allowed():
            raise DelegationDisabled(
                "worker delegation is disabled; enable it with "
                "ULTRON_TOOLS_ALLOWED=workers"
            )
        title = str(title or "").strip()
        if not title:
            raise WorkerError("a task needs a title")
        if len(title) > MAX_TITLE:
            raise WorkerError(f"title is longer than {MAX_TITLE} characters")
        description = str(description or "")
        if len(description) > MAX_DESCRIPTION:
            raise WorkerError(
                f"description is longer than {MAX_DESCRIPTION} characters"
            )
        provider = str(provider or "fake").strip().lower()
        self.registry.get(provider)  # UnknownProvider is clearer than a late failure
        cleaned = _task_metadata(metadata)
        stored_path = self.projects.accept(project_path)
        task = self.store.create_task(
            title=title,
            description=description,
            provider=provider,
            priority=max(0, min(int(priority), 100)),
            project_path=stored_path,
            metadata=cleaned,
            review_required=review_required,
        )
        self._pending_created.add(task.id)
        self.store.append_event(
            task.id,
            "task_created",
            message=f"queued for provider {provider}",
            data={"provider": provider, "priority": task.priority},
        )
        return self.status(task.id)

    def register_project(self, path: str, *, persist: bool = False) -> str:
        """Register a project directory for delegation.

        Registration is an explicit operator action. ``persist`` also writes
        the path to the registry file.
        """
        resolved = self.projects.register(path)
        if persist:
            self.projects.persist()
        return resolved

    def create_and_submit(self, **kwargs: Any) -> dict[str, Any]:
        """Create and submit as one admission step.

        The manager lock is held across both calls, so shutdown cannot start
        between them. An accepted task is therefore always submitted; it can
        never be left pending by a shutdown race.
        """
        with self._lock:
            task = self.create_task(**kwargs)
            return self.submit(task["id"])

    def _delegation_allowed(self) -> bool:
        """Policy is authoritative, including for the HTTP surface."""
        if self._policy_check is not None:
            return bool(self._policy_check("delegate_coding_task"))
        from ultron.server import ultron_policy

        return ultron_policy.allowed("delegate_coding_task")

    def _enqueue_locked(self, task_id: str) -> None:
        """Insert by priority (high first), then by creation time."""
        task = self.store.require_task(task_id)
        key = (task.priority, -task.created_at)
        index = 0
        while index < len(self._queued):
            other = self.store.require_task(self._queued[index])
            if key > (other.priority, -other.created_at):
                break
            index += 1
        self._queued.insert(index, task_id)

    # -- submission and dispatch ---------------------------------------
    def submit(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            if self._closing:
                raise WorkerShuttingDown("worker manager is shutting down")
            if not self._delegation_allowed():
                raise DelegationDisabled(
                    "worker delegation is disabled; enable it with "
                    "ULTRON_TOOLS_ALLOWED=workers"
                )
            task = self.store.require_task(task_id)
            if task.status is not TaskStatus.PENDING:
                raise InvalidTransition(
                    f"task {task_id} is {task.status.value}, not pending"
                )
            worker = self.registry.require(task.provider)
            lease = self.store.acquire_lease(
                task_id,
                worker_id=worker.provider_id,
                owner_id=self.instance_id,
                ttl_seconds=self.lease_ttl,
            )
            if lease is None:
                raise WorkerBusy(
                    f"task {task_id} is already claimed by another worker session"
                )
            try:
                self.store.update_task(task_id, status=TaskStatus.ASSIGNED)
            except Exception:
                self.store.release_lease(task_id, owner_id=self.instance_id)
                raise
            self._pending_created.discard(task_id)
            self.store.append_event(
                task_id,
                "task_assigned",
                message=f"assigned to {task.provider}",
                data={"provider": task.provider},
            )
            self._enqueue_locked(task_id)
            self._dispatch_locked()
        return self.status(task_id)

    def _dispatch_locked(self) -> None:
        while (
            not self._closing
            and len(self._slots) < self.max_concurrent
            and self._queued
        ):
            task_id = self._queued.pop(0)
            thread = threading.Thread(
                target=self._run_task,
                args=(task_id,),
                name=f"worker-task-{task_id}",
                daemon=True,
            )
            self._slots.add(task_id)
            self._executions[task_id] = thread
            thread.start()

    def _run_task(self, task_id: str) -> None:
        with self._lock:
            self._finishing.add(threading.current_thread())
        try:
            self._execute(task_id)
        finally:
            self._finish_execution(task_id)

    def _finish_execution(self, task_id: str) -> None:
        """Forget this thread. A slot frees only when the task is terminal too."""
        with self._lock:
            self._executions.pop(task_id, None)
            self._worker_ids.pop(task_id, None)
            self._release_slot_if_done_locked(task_id)
            self._finishing.discard(threading.current_thread())

    def _release_slot_if_done_locked(self, task_id: str) -> None:
        """Free a concurrency slot only when both halves of the work are done.

        A provider may keep working in its own thread after ``submit()``
        returns, and a submit thread may outlive a timeout. The slot is held
        until the task is terminal *and* no manager thread still runs it.
        """
        if task_id not in self._slots:
            return
        thread = self._executions.get(task_id)
        if thread is not None and thread.is_alive():
            return
        task = self.store.get_task(task_id)
        if (
            task is not None
            and task.status not in TERMINAL_STATUSES
            and task.status is not TaskStatus.RECONCILIATION
        ):
            # Reconciliation means no provider work remains, so it must not
            # hold a concurrency slot forever.
            return
        self._slots.discard(task_id)
        self._dispatch_locked()

    def _execute(self, task_id: str) -> None:
        worker_task_id: str | None = None
        try:
            task = self.store.require_task(task_id)
            worker = self.registry.require(task.provider)
            self.store.update_task(
                task_id,
                status=TaskStatus.RUNNING,
                started_at=self.store._clock(),
            )
            self.store.append_event(
                task_id, "worker_started", message=f"{task.provider} started"
            )
            spec = self._spec_for(task)
            # The deadline covers provider startup too, not just generation.
            with self._lock:
                current = self.store.require_task(task_id)
                if current.status in (TaskStatus.RUNNING, TaskStatus.ASSIGNED):
                    self._start_heartbeat(task_id)
                    self._start_timer(task_id, spec.timeout_seconds)
            # A fast provider can emit its terminal event before submit()
            # returns its id. Buffer events until the id is stored.
            buffer: list[WorkerEvent] = []
            buffer_lock = threading.Lock()
            ready = threading.Event()

            def sink(event: WorkerEvent) -> None:
                with buffer_lock:
                    if not ready.is_set():
                        buffer.append(event)
                        return
                self._sink(task_id)(event)

            # Give the provider its only door to OpenUltron: a channel bound
            # to this task. It is unbound when submit() returns, so a provider
            # cannot keep acting after the manager has stopped driving it.
            channel = ProtocolClient(self, task_id, provider=task.provider)
            bind = getattr(worker, "bind_protocol", None)
            if callable(bind):
                bind(task_id, channel)
            try:
                worker_task_id = worker.submit(spec, sink)
            finally:
                unbind = getattr(worker, "unbind_protocol", None)
                if callable(unbind):
                    unbind(task_id)
            if not isinstance(worker_task_id, str) or not worker_task_id:
                raise WorkerError("worker returned an empty task id")
            with self._lock:
                self.store.update_task(task_id, worker_task_id=worker_task_id)
                self._worker_ids[task_id] = worker_task_id
            self.store.append_event(
                task_id,
                "worker_accepted",
                message="worker accepted the task",
                data={"worker_task_id": worker_task_id},
            )
            self._record_execution_identity(task_id, worker, worker_task_id)
            with buffer_lock:
                ready.set()
                pending, buffer[:] = list(buffer), []
            for event in pending:
                self._sink(task_id)(event)
            self._stop_if_cancelled(task_id, worker, worker_task_id)
        except Exception as exc:  # noqa: BLE001 - provider errors become task state
            self._fail(task_id, _user_error(exc), worker_task_id)

    def _record_execution_identity(
        self, task_id: str, worker: TaskWorker, worker_task_id: str
    ) -> None:
        """Persist a provider-declared execution identity, if it has one.

        A provider without one (a remote service, or the fake double) is not
        forced to invent a process. A local process adapter returns PID,
        creation time and execution id so recovery can verify ownership.
        """
        try:
            raw = worker.execution_identity(worker_task_id)
        except Exception as exc:  # noqa: BLE001 - identity is not execution
            logger.warning(
                "worker %s did not report an execution identity",
                getattr(worker, "provider_id", "?"),
                exc_info=True,
            )
            self.store.append_event(
                task_id,
                "execution_identity_unavailable",
                message=_user_error(exc),
            )
            return
        if raw is None:
            return
        try:
            identity = ExecutionIdentity.from_mapping(raw)
        except ValueError as exc:
            # The provider claimed a local execution but did not supply a
            # usable identity. Remember that, so recovery cannot fall back to
            # trusting the provider's own claim.
            self.store.update_task(
                task_id,
                execution_identity={"invalid": True, "reason": str(exc)},
            )
            self.store.append_event(
                task_id,
                "execution_identity_invalid",
                message=str(exc),
            )
            return
        self.store.update_task(
            task_id, execution_identity=identity.to_dict()
        )
        self.store.append_event(
            task_id,
            "execution_identity_recorded",
            message="the provider reported a verifiable local execution",
            data=identity.to_dict(),
        )

    def _stop_if_cancelled(
        self, task_id: str, worker: TaskWorker, worker_task_id: str
    ) -> None:
        """A cancel or timeout that arrived while submit() was running wins."""
        with self._lock:
            current = self.store.get_task(task_id)
            if current is None or current.status is TaskStatus.COMPLETED:
                return
            if (
                current.status not in TERMINAL_STATUSES
                and current.status is not TaskStatus.CANCELLING
            ):
                return
            late_cancel = current.status is TaskStatus.CANCELLING
        try:
            worker.cancel(worker_task_id)
        except Exception:  # noqa: BLE001 - the task is already resolved
            logger.debug("late cancel failed for %s", task_id, exc_info=True)
        if not late_cancel:
            return
        with self._lock:
            current = self.store.get_task(task_id)
            if current is None or current.status is not TaskStatus.CANCELLING:
                return
            self.store.finish_task(
                task_id,
                status=TaskStatus.CANCELLED,
                event_type="cancelled",
                message="the provider stopped after a late submit",
                completed_at=self.store._clock(),
            )
            self._release(task_id)
            self._release_slot_if_done_locked(task_id)
            self._settle_task_approvals(task_id)

    def _spec_for(self, task: TaskRecord) -> TaskSpec:
        metadata = dict(task.metadata or {})
        timeout = metadata.get("timeout_seconds")
        if not isinstance(timeout, (int, float)) or timeout <= 0:
            timeout = self.default_timeout
        return TaskSpec(
            id=task.id,
            title=task.title,
            description=task.description,
            project_path=task.project_path,
            priority=task.priority,
            metadata=metadata,
            timeout_seconds=float(timeout),
        )

    def _start_timer(self, task_id: str, timeout: float | None) -> None:
        seconds = float(timeout or self.default_timeout)
        timer = threading.Timer(seconds, self._on_timeout, args=(task_id,))
        timer.daemon = True
        old = self._timers.pop(task_id, None)
        if old is not None:
            old.cancel()
        self._timers[task_id] = timer
        timer.start()

    def _start_heartbeat(self, task_id: str) -> None:
        stop = threading.Event()

        def beat() -> None:
            interval = max(5.0, self.lease_ttl / 3.0)
            while not stop.wait(interval):
                try:
                    kept = self.store.heartbeat_lease(
                        task_id,
                        owner_id=self.instance_id,
                        ttl_seconds=self.lease_ttl,
                    )
                except Exception:  # noqa: BLE001 - a lost lease ends the beat
                    return
                if not kept:
                    return

        thread = threading.Thread(
            target=beat, name=f"worker-lease-{task_id}", daemon=True
        )
        old = self._heartbeats.pop(task_id, None)
        if old is not None:
            old[1].set()
        self._heartbeats[task_id] = (thread, stop)
        thread.start()

    # -- provider events ------------------------------------------------
    def _sink(self, task_id: str) -> Callable[[WorkerEvent], None]:
        def on_event(event: WorkerEvent) -> None:
            try:
                self._handle_event(task_id, event)
            except Exception:  # noqa: BLE001 - never raise inside a provider
                logger.warning(
                    "worker event for %s failed", task_id, exc_info=True
                )

        return on_event

    def _handle_event(self, task_id: str, event: WorkerEvent) -> None:
        # Register as in-flight before any store work. close() sets _closing
        # under the same lock, so either this callback is counted and drained,
        # or it sees the close and never touches the database.
        with self._lock:
            if self._closing or self.store.closed:
                return
            self._callbacks_inflight += 1
            self._callbacks_done.clear()
        try:
            kind = str(event.kind or "").strip().lower()
            if kind in _TERMINAL_EVENT_KINDS:
                # The terminal state is written (and logged once) by the manager.
                self._finish_from_provider(task_id, TaskStatus(kind), event)
                return
            with self._lock:
                if self._closing or self.store.closed:
                    return
                task = self.store.get_task(task_id)
                if task is not None and task.status in TERMINAL_STATUSES:
                    return  # late progress for a task that already finished
                data = dict(event.data or {})
                if event.progress is not None:
                    data.setdefault("progress", event.progress)
                self.store.append_event(
                    task_id,
                    kind or "progress",
                    message=event.message,
                    data=data,
                )
                if event.progress is not None and task is not None:
                    self.store.update_task(task_id, progress=float(event.progress))
        finally:
            with self._lock:
                self._callbacks_inflight = max(0, self._callbacks_inflight - 1)
                if self._callbacks_inflight == 0:
                    self._callbacks_done.set()

    def _finish_from_provider(
        self, task_id: str, target: TaskStatus, event: WorkerEvent | None = None
    ) -> None:
        # Phase 1: snapshot under the lock. Provider calls runs outside it, so
        # a slow result() cannot block status, cancel or shutdown.
        with self._lock:
            task = self.store.get_task(task_id)
            if task is None or task.status in TERMINAL_STATUSES:
                return
            status = _provider_terminal_status(task.status, target)
            if status is None:
                self.store.append_event(
                    task_id,
                    "state_conflict",
                    message=(
                        f"ignored {target.value} while task was "
                        f"{task.status.value}"
                    ),
                )
                return
            provider = task.provider
            worker_id = task.worker_task_id
        result = self._collect_result(provider, worker_id)
        verification: Verification | None = None
        if status is TaskStatus.COMPLETED:
            if result is None or str(result.get("error") or "").strip():
                # "Completed" with no retrievable result, or with an error
                # in the result, is contradictory. Do not write success.
                reason = (
                    "the provider reported completion but returned no "
                    "retrievable result"
                )
                if result is not None:
                    reason = (
                        "the provider reported completion with a "
                        f"contradictory result: {result.get('error')}"
                    )
                self._mark_reconciliation(task_id, reason)
                return
            verification = verify_result(result)
            result = {
                **result,
                "verification": verification.to_dict(),
            }
        # Phase 2: the row may have moved while the provider call ran. Re-read
        # it and let a concurrent cancel or terminal event win.
        with self._lock:
            current = self.store.get_task(task_id)
            if current is None or current.status in TERMINAL_STATUSES:
                return
            status = _provider_terminal_status(current.status, target)
            if status is None:
                self.store.append_event(
                    task_id,
                    "state_conflict",
                    message=(
                        f"ignored {target.value} while task was "
                        f"{current.status.value}"
                    ),
                )
                return
            rejected_completion = (
                current.status is TaskStatus.CANCELLING
                and target is TaskStatus.COMPLETED
            )
            error = None
            if status is TaskStatus.FAILED:
                error = (
                    (result or {}).get("error")
                    or (event.message if event is not None else None)
                    or "worker reported failure"
                )
            elif status is TaskStatus.INTERRUPTED:
                error = (
                    (result or {}).get("error")
                    or (event.message if event is not None else None)
                    or "interrupted"
                )
            data = dict(event.data or {}) if event is not None else {}
            if event is not None:
                data.setdefault("provider_event", str(event.kind))
            if rejected_completion:
                data["completion_rejected"] = True
            if verification is not None:
                data["verified"] = verification.verified
                if not verification.verified:
                    data["verification_reasons"] = list(verification.reasons)
            if error:
                data["error"] = error
            message = (
                event.message if event is not None and event.message else None
            ) or _finish_message(status)
            if verification is not None and not verification.verified:
                message = (
                    f"{message} (the result is not verified for review)"
                )
            if rejected_completion:
                message = (
                    "the provider reported completion after a cancellation; "
                    "the task stays cancelled"
                )
            # One transaction: the terminal row and its one authoritative
            # terminal event are both durable, or neither is.
            self.store.finish_task(
                task_id,
                status=status,
                event_type=status.value,
                message=message,
                data=data,
                completed_at=self.store._clock(),
                result=result,
                error=error,
                **(({"progress": 100.0}
                    if status is TaskStatus.COMPLETED else {})),
            )
            self._release(task_id)
            self._release_slot_if_done_locked(task_id)
            self._settle_task_approvals(task_id)

    def _collect_result(
        self, provider: str, worker_id: str | None
    ) -> dict[str, Any] | None:
        if not worker_id:
            return None
        try:
            worker = self.registry.get(provider)
            result = worker.result(worker_id)
        except (ResultNotReady, UnknownProvider, TaskNotFound):
            return None
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "worker %s result failed", provider, exc_info=True
            )
            return {"summary": "", "error": _user_error(exc)}
        return result.to_dict()

    def _fail(
        self, task_id: str, error: str, worker_task_id: str | None = None
    ) -> None:
        with self._lock:
            task = self.store.get_task(task_id)
            if task is None or task.status in TERMINAL_STATUSES:
                return
            self.store.finish_task(
                task_id,
                status=TaskStatus.FAILED,
                event_type="failed",
                message=error,
                data={"error": error},
                completed_at=self.store._clock(),
                error=error,
                **( {"worker_task_id": worker_task_id}
                    if worker_task_id else {}),
            )
            self._release(task_id)
            self._release_slot_if_done_locked(task_id)
            self._settle_task_approvals(task_id)

    def _on_timeout(self, task_id: str) -> None:
        with self._lock:
            if self._closing:
                return  # shutdown owns the state now
            self._timeouts_inflight += 1
            self._timeouts_done.clear()
        try:
            self._run_timeout(task_id)
        finally:
            with self._lock:
                self._timeouts_inflight -= 1
                if self._timeouts_inflight <= 0:
                    self._timeouts_done.set()

    def _run_timeout(self, task_id: str) -> None:
        try:
            task = self.store.require_task(task_id)
        except TaskNotFound:
            return
        if task.status in TERMINAL_STATUSES:
            return
        # Ask the provider to stop first; the task is failed either way.
        worker_id = task.worker_task_id
        if worker_id:
            try:
                self.registry.get(task.provider).cancel(worker_id)
            except Exception:  # noqa: BLE001
                logger.debug("timeout cancel failed for %s", task_id, exc_info=True)
        self._fail(
            task_id,
            f"task timed out after "
            f"{_timeout_of(task):.0f}s",
        )

    # -- user operations ------------------------------------------------
    def cancel(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            self._ensure_open()
            task = self.store.require_task(task_id)
            if task.status in TERMINAL_STATUSES:
                return self.status(task_id)
            if task.status is TaskStatus.RECONCILIATION:
                # Uncertain provider state still has a safe way out.
                return self._resolve_reconciliation_locked(
                    task,
                    TaskStatus.CANCELLED,
                    "cancelled by the user while reconciliation was pending",
                )
            if task.status is TaskStatus.PENDING:
                self.store.finish_task(
                    task_id,
                    status=TaskStatus.CANCELLED,
                    event_type="cancelled",
                    message="cancelled before assignment",
                )
                self._settle_task_approvals(task_id)
                return self.status(task_id)
            if task.status is TaskStatus.ASSIGNED and task_id not in self._slots:
                if task_id in self._queued:
                    self._queued.remove(task_id)
                self.store.finish_task(
                    task_id,
                    status=TaskStatus.CANCELLED,
                    event_type="cancelled",
                    message="cancelled before it started",
                )
                self._release(task_id)
                self._release_slot_if_done_locked(task_id)
                self._settle_task_approvals(task_id)
                return self.status(task_id)
            self.store.update_task(task_id, status=TaskStatus.CANCELLING)
            self.store.append_event(
                task_id,
                "cancellation_requested",
                message="the user asked to cancel this task",
            )
            worker_id = task.worker_task_id or self._worker_ids.get(task_id)
            provider = task.provider
        if worker_id is None and task_id in self._slots:
            # submit() may still be running. Give it a bounded chance to
            # return its id so the provider can actually be stopped.
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with self._lock:
                    current = self.store.get_task(task_id)
                    worker_id = (
                        (current.worker_task_id if current else None)
                        or self._worker_ids.get(task_id)
                    )
                    if (
                        current is None
                        or current.status is not TaskStatus.CANCELLING
                    ):
                        break
                if worker_id:
                    break
                time.sleep(0.01)
        stopped = False
        if worker_id:
            try:
                stopped = bool(self.registry.get(provider).cancel(worker_id))
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self.store.append_event(
                        task_id,
                        "cancellation_failed",
                        message=_user_error(exc),
                    )
        with self._lock:
            current = self.store.get_task(task_id)
            if current is not None and current.status is TaskStatus.CANCELLING:
                if stopped:
                    self.store.finish_task(
                        task_id,
                        status=TaskStatus.CANCELLED,
                        event_type="cancelled",
                        message="the worker stopped",
                        completed_at=self.store._clock(),
                    )
                    self._release(task_id)
                    self._release_slot_if_done_locked(task_id)
                    self._settle_task_approvals(task_id)
                elif (
                    current.worker_task_id is None
                    and task_id not in self._slots
                ):
                    self.store.finish_task(
                        task_id,
                        status=TaskStatus.CANCELLED,
                        event_type="cancelled",
                        message="the worker never accepted the task",
                        completed_at=self.store._clock(),
                    )
                    self._release(task_id)
                    self._release_slot_if_done_locked(task_id)
                    self._settle_task_approvals(task_id)
        return self.status(task_id)

    def resolve_reconciliation(
        self, task_id: str, *, status: str, reason: str
    ) -> dict[str, Any]:
        """Resolve a task whose provider state is uncertain.

        Only an explicit, recorded decision moves a reconciliation task to a
        terminal state. Repeated calls are idempotent.
        """
        try:
            target = TaskStatus(str(status or "").strip().lower())
        except ValueError as exc:
            raise WorkerError(
                f"unknown resolution status {status!r}"
            ) from exc
        allowed = {
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
            TaskStatus.INTERRUPTED,
        }
        if target not in allowed:
            raise WorkerError(
                "a reconciliation can only be resolved as completed, failed, "
                "cancelled or interrupted"
            )
        reason = str(reason or "").strip()
        if not reason:
            raise WorkerError("a resolution needs a reason")
        with self._lock:
            self._ensure_open()
            task = self.store.require_task(task_id)
            if task.status in TERMINAL_STATUSES:
                if task.status is target:
                    return {
                        "task_id": task_id,
                        "status": task.status.value,
                        "action": "already_resolved",
                    }
                raise InvalidTransition(
                    f"task {task_id} already finished as {task.status.value}"
                )
            if task.status is not TaskStatus.RECONCILIATION:
                raise InvalidTransition(
                    f"task {task_id} is {task.status.value}, not in reconciliation"
                )
            if target is TaskStatus.COMPLETED:
                verification = verify_result(task.result)
                if not verification.verified:
                    detail = "; ".join(verification.reasons) or "no evidence"
                    raise WorkerError(
                        "cannot resolve to completed without a verified "
                        f"result: {detail}"
                    )
            return self._resolve_reconciliation_locked(task, target, reason)

    def _resolve_reconciliation_locked(
        self, task: TaskRecord, target: TaskStatus, reason: str
    ) -> dict[str, Any]:
        error = reason if target in {
            TaskStatus.FAILED,
            TaskStatus.INTERRUPTED,
        } else None
        self.store.finish_task(
            task.id,
            status=target,
            event_type="reconciliation_resolved",
            message=reason,
            data={"status": target.value, "reason": reason},
            completed_at=self.store._clock(),
            error=error,
        )
        self._release(task.id)
        self._release_slot_if_done_locked(task.id)
        self._settle_task_approvals(task.id)
        return self.status(task.id)

    def _ensure_open(self) -> None:
        """Reject an operation whose store has been closed.

        Admission already raises WorkerShuttingDown while closing. This covers
        reads and user operations after a completed shutdown: they get the
        same typed 503 instead of a raw sqlite3 error.
        """
        if self.store.closed:
            raise WorkerShuttingDown("the worker task store is closed")

    def status(self, task_id: str) -> dict[str, Any]:
        self._ensure_open()
        task = self.store.require_task(task_id)
        self._sync_review(task)
        task = self.store.require_task(task_id)
        latest = self.store.latest_event(task_id)
        lease = self.store.get_lease(task_id)
        data = {
            **self._status_data(task),
            "latest_event": latest,
            "result_available": task.result is not None,
            "queued": task_id in self._queued,
            "lease": lease.to_dict() if lease else None,
            "manager_instance": self.instance_id,
        }
        data.update(self._display_fields(task))
        return data

    def _display_fields(
        self,
        task: TaskRecord,
        attention: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """The derived approval state, shared by status and list views."""
        if task.status in TERMINAL_STATUSES:
            return {}
        waiting = (
            self._task_approvals(task.id) if attention is None else attention
        )
        if not waiting:
            return {}
        return {
            "display_state": "waiting_for_approval",
            "pending_approvals": waiting,
        }

    def _task_approvals(self, task_id: str) -> list[dict[str, Any]]:
        return self._broker_attention().get(task_id, [])

    def _broker_attention(self) -> dict[str, list[dict[str, Any]]]:
        """Pending broker approvals grouped by task. Read-only.

        The approval store is only read when one already exists for this
        manager; a status query never creates a database as a side effect.
        """
        store = self._approvals
        if store is None and self._approval_factory is not None:
            try:
                with self._review_lock:
                    if self._approvals is None:
                        self._approvals = self._approval_factory()
                    store = self._approvals
            except Exception:  # noqa: BLE001 - status must not fail
                return {}
        if store is None:
            return {}
        try:
            pending = store.list_pending()
        except Exception:  # noqa: BLE001
            logger.debug("approval lookup failed", exc_info=True)
            return {}
        grouped: dict[str, list[dict[str, Any]]] = {}
        for action in pending:
            payload = getattr(action, "payload", {}) or {}
            task_id = str(payload.get("task_id") or "")
            if not task_id:
                continue
            grouped.setdefault(task_id, []).append(
                {
                    "id": action.id,
                    "description": action.description,
                    "operation": (
                        f"{payload.get('service')}.{payload.get('operation')}"
                        if payload.get("service") and payload.get("operation")
                        else "broker_operation"
                    ),
                    "expires_at": action.expires_at,
                    "status": action.status,
                }
            )
        return grouped

    def _settle_task_approvals(self, task_id: str) -> None:
        """Deny live approvals bound to a task that has ended.

        A person must not be asked to approve an action for a task that can
        never resume. Only pending or approved rows can be denied; an approval
        that is already executing is left alone.
        """
        store = self._approvals
        if store is None:
            return
        try:
            pending = store.list_pending()
        except Exception:  # noqa: BLE001 - settling is best effort
            logger.debug("approval settle lookup failed", exc_info=True)
            return
        for action in pending:
            payload = getattr(action, "payload", {}) or {}
            if str(payload.get("task_id") or "") != task_id:
                continue
            try:
                store.deny_action(action.id)
            except Exception:  # noqa: BLE001
                logger.debug(
                    "could not settle approval %s", action.id, exc_info=True
                )

    def list_tasks(
        self,
        *,
        status: TaskStatus | str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        self._ensure_open()
        tasks = self.store.list_tasks(status=status, limit=limit, offset=offset)
        actions = self._approval_batch(tasks)
        attention = self._broker_attention()
        out = []
        for task in tasks:
            self._sync_review(task, actions=actions)
            task = self.store.require_task(task.id)
            data = self._status_data(task)
            data.update(self._display_fields(task, attention.get(task.id)))
            out.append(data)
        return out

    @staticmethod
    def _status_data(task: TaskRecord) -> dict[str, Any]:
        """Status is lightweight: no diff or test output."""
        data = task.to_dict()
        result = data.pop("result", None)
        data.pop("metadata", None)  # provider controls stay out of status
        if isinstance(result, dict):
            data["result_summary"] = result.get("summary")
            data["result_error"] = result.get("error")
            data["files_changed"] = len(result.get("files_changed") or [])
            proof = result.get("verification")
            data["result_verified"] = bool(
                isinstance(proof, Mapping) and proof.get("verified") is True
            )
        else:
            data["result_summary"] = None
            data["result_error"] = None
            data["files_changed"] = 0
            data["result_verified"] = False
        return data

    def events(
        self, task_id: str, *, after_id: int = 0, limit: int = 500
    ) -> list[dict[str, Any]]:
        self._ensure_open()
        self.store.require_task(task_id)
        return self.store.list_events(task_id, after_id=after_id, limit=limit)

    def result(self, task_id: str) -> dict[str, Any]:
        self._ensure_open()
        task = self.store.require_task(task_id)
        if task.status is not TaskStatus.COMPLETED:
            raise ResultNotReady(
                f"task {task_id} is {task.status.value}; no result is available"
            )
        if not task.result:
            raise ResultNotReady(f"task {task_id} has no stored result")
        if task.result_retrieved_at is None:
            self.store.mark_result_retrieved(task_id)
            self.store.append_event(
                task_id,
                "result_retrieved",
                message="result returned to the caller",
            )
        return task.result

    def changes(self, task_id: str) -> list[dict[str, Any]]:
        result = self.result(task_id)
        changes = result.get("files_changed")
        return changes if isinstance(changes, list) else []

    # -- structured worker protocol ------------------------------------
    def _protocol_handler(self) -> Any:
        """One protocol handler per manager, sharing the broker and store."""
        with self._lock:
            if self._protocol is None:
                from ultron.broker import get_broker
                from ultron.workers.protocol import WorkerProtocol

                self._protocol = WorkerProtocol(
                    self.store, get_broker(), self._approval_store()
                )
            return self._protocol

    def ingest_worker_message(
        self,
        task_id: str,
        message: Any,
        *,
        spawn_subtasks: bool = False,
    ) -> dict[str, Any]:
        """Validate, record and act on one structured worker message.

        This is the only entry point a provider adapter needs. It is not an
        HTTP endpoint: a worker cannot call it directly. The response is meant
        to be delivered back to the worker.
        """
        self._ensure_open()
        self.store.require_task(task_id)
        return self._protocol_handler().handle(
            task_id,
            message,
            spawn=self._spawn_subtask if spawn_subtasks else None,
        )

    def _spawn_subtask(
        self, subtask: Mapping[str, Any], parent_id: str
    ) -> dict[str, Any]:
        parent = self.store.require_task(parent_id)
        metadata: dict[str, Any] = {"parent_task_id": parent_id}
        depends = subtask.get("depends_on")
        if isinstance(depends, (list, tuple)) and depends:
            metadata["depends_on"] = list(depends)
        return self.create_and_submit(
            title=str(subtask.get("title") or "subtask"),
            description=str(subtask.get("description") or ""),
            project_path=parent.project_path,
            provider=parent.provider,
            priority=parent.priority,
            metadata=metadata,
            review_required=parent.review_status is ReviewStatus.REVIEW_REQUIRED,
        )

    def worker_messages(
        self, task_id: str, *, limit: int = 200
    ) -> list[dict[str, Any]]:
        """The stored protocol message log for one task."""
        self._ensure_open()
        self.store.require_task(task_id)
        return self.store.list_worker_messages(task_id, limit=limit)

    # -- review / approval ---------------------------------------------
    def request_review(self, task_id: str) -> dict[str, Any]:
        """Queue or reuse the approval for a completed result.

        Atomic for one task: concurrent callers all receive the same persisted
        approval id, and an expired or missing reference is cleared before a
        replacement is created.
        """
        with self._review_lock:
            self._ensure_open()
            task = self.store.require_task(task_id)
            if task.status is not TaskStatus.COMPLETED:
                raise InvalidTransition(
                    f"task {task_id} is {task.status.value}; only a completed "
                    "result can be reviewed"
                )
            if task.review_status is ReviewStatus.NOT_REQUIRED:
                return {"review_status": ReviewStatus.NOT_REQUIRED.value}
            verification = verify_result(task.result)
            if not verification.verified:
                detail = "; ".join(verification.reasons) or "no evidence"
                raise WorkerError(
                    "the task has no verified result to review: " + detail
                )
            proof = (task.result or {}).get("verification")
            if not (
                isinstance(proof, Mapping)
                and proof.get("verified") is True
            ):
                # Persist the verdict so status() and the approval payload
                # agree with the check that just passed.
                updated = {
                    **(task.result or {}),
                    "verification": verification.to_dict(),
                }
                task = self.store.update_task(task_id, result=updated)
            existing = _approval_id(task)
            if existing:
                synced = self._sync_review(task)
                if synced is not None:
                    return synced
                task = self.store.require_task(task_id)
                existing = _approval_id(task)
                if existing:
                    # Still pending: never queue a second approval.
                    return {
                        "review_status": task.review_status.value,
                        "approval_id": existing,
                    }
            return self._create_review(task)

    def _create_review(self, task: TaskRecord) -> dict[str, Any]:
        result = task.result or {}
        verification = verify_result(result)
        payload = {
            "task_id": task.id,
            "title": task.title,
            "provider": task.provider,
            "summary": result.get("summary", ""),
            "files_changed": result.get("files_changed") or [],
            "diff": str(result.get("diff") or "")[:20000],
            "warnings": result.get("warnings") or [],
            "verification": verification.to_dict(),
        }
        permission_key = f"worker_result:{task.id}"
        try:
            store = self._approval_store()
            finder = getattr(store, "find_pending_by_permission_key", None)
            action = finder(permission_key) if callable(finder) else None
            if action is None:
                # Insert-if-absent in one transaction, so a second manager
                # instance on the same database reuses this approval instead
                # of creating a phantom one.
                insert = getattr(store, "queue_unique_action", None)
                if not callable(insert):
                    insert = store.queue_action
                action = insert(
                    action_type="worker_result",
                    description=f"Review worker result: {task.title}",
                    payload=payload,
                    permission_key=permission_key,
                    tier="medium",
                    ttl_hours=72,
                )
        except Exception as exc:  # noqa: BLE001 - review is optional on failure
            self.store.append_event(
                task.id,
                "approval_failed",
                message=f"could not queue approval: {_user_error(exc)}",
            )
            raise WorkerError(
                f"could not queue the approval request: {_user_error(exc)}"
            ) from exc
        metadata = dict(task.metadata or {})
        metadata["approval_id"] = action.id
        self.store.update_task(
            task.id,
            review_status=ReviewStatus.REVIEW_REQUIRED,
            metadata=metadata,
        )
        self.store.append_event(
            task.id,
            "approval_requested",
            message="the result waits for user approval",
            data={"approval_id": action.id},
        )
        return {
            "review_status": ReviewStatus.REVIEW_REQUIRED.value,
            "approval_id": action.id,
        }

    def _approval_batch(
        self, tasks: list[TaskRecord]
    ) -> dict[str, Any] | None:
        """One lookup for every task awaiting review, or None on failure.

        ``None`` tells ``_sync_review`` to fall back to a per-task read rather
        than treat every id as missing.
        """
        ids = []
        for task in tasks:
            if task.review_status is not ReviewStatus.REVIEW_REQUIRED:
                continue
            approval_id = _approval_id(task)
            if approval_id:
                ids.append(approval_id)
        if not ids:
            return {}
        store = self._approval_store()
        batch = getattr(store, "get_actions", None)
        try:
            if callable(batch):
                return batch(sorted(set(ids)))
            found = {}
            for approval_id in sorted(set(ids)):
                action = store.get_action(approval_id)
                if action is not None:
                    found[approval_id] = action
            return found
        except Exception:  # noqa: BLE001 - listing must not fail on approvals
            logger.warning("batch approval lookup failed", exc_info=True)
            return None

    def _sync_review(
        self, task: TaskRecord, *, actions: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        if task.review_status is not ReviewStatus.REVIEW_REQUIRED:
            return None
        # Serialise the transition so two status readers cannot both append
        # the same approval event, and re-read the row under the lock.
        with self._review_lock:
            current = self.store.require_task(task.id)
            if current.review_status is not ReviewStatus.REVIEW_REQUIRED:
                return None
            approval_id = _approval_id(current)
            if not approval_id:
                return None
            if actions is not None:
                action = actions.get(approval_id)
            else:
                try:
                    action = self._approval_store().get_action(approval_id)
                except Exception:  # noqa: BLE001 - approval DB may not exist
                    return None
            if action is None:
                return self._drop_approval_reference(
                    current,
                    approval_id,
                    reason="the approval record no longer exists",
                    event_type="approval_missing",
                )
            state = _approval_state(action)
            if state == "expired":
                return self._drop_approval_reference(
                    current,
                    approval_id,
                    reason="the approval expired",
                    event_type="approval_expired",
                )
            if state == "pending":
                return None
            if state == "approved":
                fresh = self.store.update_task(
                    current.id, review_status=ReviewStatus.APPROVED
                )
                self.store.append_event(
                    current.id,
                    "approval_granted",
                    message="the user approved the result",
                    data={"approval_id": approval_id},
                )
            elif state == "denied":
                fresh = self.store.update_task(
                    current.id, review_status=ReviewStatus.REJECTED
                )
                self.store.append_event(
                    current.id,
                    "approval_rejected",
                    message="the user rejected the result",
                    data={"approval_id": approval_id},
                )
            else:  # unknown store state: stay pending, change nothing
                return None
            return {
                "review_status": fresh.review_status.value,
                "approval_id": approval_id,
            }

    def _drop_approval_reference(
        self,
        task: TaskRecord,
        approval_id: str,
        *,
        reason: str,
        event_type: str,
    ) -> dict[str, Any] | None:
        """Clear a stale approval id so a fresh review can be requested."""
        metadata = dict(task.metadata or {})
        if metadata.get("approval_id") != approval_id:
            return None  # a concurrent request already replaced it
        metadata.pop("approval_id", None)
        if approval_id:
            settled = list(metadata.get("settled_approval_ids") or [])
            settled.append(str(approval_id))
            metadata["settled_approval_ids"] = settled[-20:]
        self.store.update_task(task.id, metadata=metadata)
        self.store.append_event(
            task.id,
            event_type,
            message=f"{reason}; a new review can be requested",
            data={"approval_id": approval_id},
        )
        return None

    def approval_store(self) -> Any:
        """The approval store this manager uses, for the approval routes."""
        return self._approval_store()

    def approval_status(self, approval_id: str) -> dict[str, Any]:
        """Read one approval's state for a running provider. No model call."""
        self._ensure_open()
        action = self._approval_store().get_action(approval_id)
        if action is None:
            raise WorkerError(f"unknown approval {approval_id}")
        from ultron.tools.approval_store import action_is_expired

        payload = dict(getattr(action, "payload", {}) or {})
        operation = (
            f"{payload.get('service')}.{payload.get('operation')}"
            if payload.get("service") and payload.get("operation")
            else ""
        )
        return {
            "id": action.id,
            "status": action.status,
            "description": action.description,
            "operation": operation,
            "expires_at": action.expires_at,
            "expired": action_is_expired(action),
        }

    def _approval_store(self) -> Any:
        with self._review_lock:
            if self._approvals is None:
                if self._approval_factory is not None:
                    self._approvals = self._approval_factory()
                else:
                    from ultron.tools.approval_store import ApprovalStore

                    self._approvals = ApprovalStore()
            return self._approvals

    # -- recovery -------------------------------------------------------
    def recover(self, task_id: str | None = None) -> list[dict[str, Any]]:
        """Reconcile tasks left by a previous process. Never resubmits."""
        self._ensure_open()
        self.store.sweep_expired_leases()
        tasks = (
            [self.store.require_task(task_id)]
            if task_id
            else self.store.recovery_candidates()
        )
        resolved = []
        for task in tasks:
            try:
                outcome = self._recover_one(task.id)
            except Exception as exc:  # noqa: BLE001 - one bad row must not stop
                logger.warning("recovery failed for %s", task.id, exc_info=True)
                outcome = self._mark_reconciliation(task.id, _user_error(exc))
            if outcome is not None:
                resolved.append(outcome)
        self.recovered = resolved
        return resolved

    def _verify_execution_owner(self, task: TaskRecord) -> OwnerIdentity:
        """Three-valued ownership check for one recorded execution."""
        try:
            identity = ExecutionIdentity.from_mapping(task.execution_identity)
        except ValueError as exc:
            return OwnerIdentity(
                alive=None,
                source="identity",
                reason=str(exc),
                workspace=task.project_path or None,
            )
        if not str(task.project_path or "").strip():
            # The provider supplies both the identity and its workspace field.
            # Without a task workspace there is no independent side to compare.
            return OwnerIdentity(
                alive=None,
                source="identity",
                reason="the task has no workspace to verify ownership against",
            )
        return identify_workspace_owner(
            task.project_path,
            identity=identity,
            inspector=self._process_inspector,
        )

    def _recover_one(self, task_id: str) -> dict[str, Any] | None:
        # Snapshot under the lock; the provider calls run outside it so a slow
        # adapter cannot block status or cancel for other tasks.
        with self._lock:
            task = self.store.get_task(task_id)
            if task is None or task.status in TERMINAL_STATUSES:
                return None
            lease = self.store.get_lease(task_id)
            if (
                lease is not None
                and lease.owner_id != self.instance_id
                and not lease.is_expired()
            ):
                # Another live manager owns this task; leave it alone.
                return None
        if task.status is TaskStatus.PENDING:
            self.store.append_event(
                task_id,
                "recovery_skipped",
                message="pending task left for an explicit submit",
            )
            return {"task_id": task_id, "status": "pending",
                    "action": "left_pending"}
        if task.status is TaskStatus.ASSIGNED and task_id not in self._slots:
            return self._resolve(
                task_id,
                TaskStatus.INTERRUPTED,
                "assigned but never started before the manager stopped",
                None,
            )
        if task.execution_identity is not None:
            # The provider named a concrete local execution. Recovery must not
            # trust a provider claim while that execution is gone or cannot
            # be proven. A workspace or command line is never used here.
            owner = self._verify_execution_owner(task)
            if owner.alive is not True:
                return self._mark_reconciliation(
                    task_id,
                    "the recorded execution ownership is not verified: "
                    f"{owner.reason or 'unknown identity'}",
                )
        try:
            worker = self.registry.get(task.provider)
        except UnknownProvider:
            return self._mark_reconciliation(
                task_id, f"provider {task.provider!r} is no longer registered"
            )
        if not self.registry.is_enabled(task.provider):
            return self._mark_reconciliation(
                task_id, f"provider {task.provider!r} is disabled"
            )
        try:
            available = worker.available()
        except Exception as exc:  # noqa: BLE001
            logger.debug("recovery health check failed", exc_info=True)
            return self._mark_reconciliation(
                task_id, f"provider unavailable: {_user_error(exc)}"
            )
        if not available:
            return self._mark_reconciliation(
                task_id, f"provider {task.provider!r} is unavailable"
            )
        context = {
            "task_id": task.id,
            "title": task.title,
            "description": task.description,
            "metadata": dict(task.metadata or {}),
            "project_path": task.project_path,
        }
        status = worker.recover(task.worker_task_id, context)
        if status is None:
            return self._mark_reconciliation(
                task_id,
                "the provider could not prove the task state",
            )
        if status.state is TaskStatus.COMPLETED:
            if task.status is TaskStatus.CANCELLING:
                return self._mark_reconciliation(
                    task_id,
                    "the provider reported completion while the task was "
                    "being cancelled",
                )
            result = None
            if status.worker_task_id:
                try:
                    result = worker.result(status.worker_task_id).to_dict()
                except Exception:  # noqa: BLE001
                    result = None
            verification = verify_result(result)
            if not verification.verified:
                # A restart is not evidence. Without structured result
                # evidence the outcome stays uncertain for manual resolution.
                detail = "; ".join(verification.reasons) or "no evidence"
                return self._mark_reconciliation(
                    task_id,
                    "the provider reported completion without a verifiable "
                    f"result: {detail}",
                )
            if result is not None:
                result = {
                    **result,
                    "verification": verification.to_dict(),
                }
            return self._resolve(task_id, TaskStatus.COMPLETED, "", result)
        if status.state is TaskStatus.FAILED:
            result = None
            if status.worker_task_id:
                try:
                    result = worker.result(status.worker_task_id).to_dict()
                except Exception:  # noqa: BLE001
                    result = None
            return self._resolve(
                task_id,
                TaskStatus.FAILED,
                status.message or "recovered as failed",
                result,
            )
        if status.state in {TaskStatus.CANCELLED, TaskStatus.INTERRUPTED}:
            return self._resolve(task_id, status.state, status.message, None)
        return self._mark_reconciliation(
            task_id, "the provider reported an inconclusive state"
        )

    def _resolve(
        self,
        task_id: str,
        status: TaskStatus,
        message: str,
        result: dict[str, Any] | None,
    ) -> dict[str, Any]:
        with self._lock:
            task = self.store.get_task(task_id)
            if task is None or task.status in TERMINAL_STATUSES:
                return {"task_id": task_id, "status": task.status.value,
                        "action": "already_resolved"}
            if status is TaskStatus.COMPLETED:
                verification = verify_result(result)
                if not verification.verified:
                    return self._mark_reconciliation(
                        task_id,
                        "completion without a verifiable result: "
                        + ("; ".join(verification.reasons) or "no evidence"),
                    )
                if result is not None:
                    result = {
                        **result,
                        "verification": verification.to_dict(),
                    }
            error = None
            if status in {TaskStatus.FAILED, TaskStatus.INTERRUPTED}:
                error = message or status.value
            self.store.finish_task(
                task_id,
                status=status,
                event_type="recovery_completed",
                message=message or f"recovered as {status.value}",
                data={"status": status.value},
                completed_at=self.store._clock(),
                result=result,
                error=error,
            )
            self._worker_ids.pop(task_id, None)
            self._release(task_id)
            self._release_slot_if_done_locked(task_id)
            self._settle_task_approvals(task_id)
            return {"task_id": task_id, "status": status.value,
                    "action": "recovered"}

    def _mark_reconciliation(self, task_id: str, reason: str) -> dict[str, Any]:
        with self._lock:
            task = self.store.get_task(task_id)
            if task is None or task.status in TERMINAL_STATUSES:
                return {"task_id": task_id, "status": "unknown",
                        "action": "skipped"}
            if task.status is not TaskStatus.RECONCILIATION:
                self.store.update_task(
                    task_id,
                    status=TaskStatus.RECONCILIATION,
                    error=reason,
                )
                self.store.append_event(
                    task_id,
                    "reconciliation_required",
                    message=reason,
                )
            self._release(task_id)
            return {"task_id": task_id, "status": "reconciliation",
                    "action": "reconciliation", "reason": reason}

    # -- shutdown -------------------------------------------------------
    @property
    def closed(self) -> bool:
        """True once shutdown has completed."""
        return self._closed

    def close(
        self, *, close_store: bool = True, timeout: float | None = None
    ) -> dict[str, Any]:
        """Run shutdown exactly once; concurrent callers wait for it.

        Returns the owner's report to callers that can take the admission
        lock. A callback or thread that outlives the budget is listed in
        ``orphans`` and keeps the store open, so no callback can ever write to
        a closed database. If a callback or reader holds the admission lock
        past the budget, the report has ``closed=False`` and the orphan
        ``manager-lock``; retry ``close()`` later. Call
        :meth:`wait_for_orphans` once the work should be done, then ``close()``
        again to finish the deferred store shutdown.
        """
        budget = self.shutdown_timeout if timeout is None else max(0.0, float(timeout))
        deadline = time.monotonic() + budget
        # A callback may hold the manager lock across a slow store write. Do
        # not wait for it without a bound: a close() that cannot take the
        # admission lock within its budget reports the lock holder and leaves
        # the store open. A later close() can retry.
        acquired = self._lock.acquire(
            timeout=max(0.0, deadline - time.monotonic())
        )
        if not acquired:
            return {
                "closed": False,
                "store_closed": self.store.closed,
                "threads_joined": 0,
                "orphans": ["manager-lock"],
                "queued_interrupted": [],
                "pending_failed": [],
                "pruned": None,
            }
        try:
            owner = not self._closing
            if owner:
                self._closing = True
                timers = list(self._timers.values())
                heartbeats = list(self._heartbeats.values())
                queued = list(self._queued)
                self._queued.clear()
                executions = dict(self._executions)
                finishing = [
                    thread for thread in self._finishing
                    if thread not in executions.values()
                ]
                # A provider can outlive the manager thread that submitted it,
                # so the slot set is the full active-task set.
                active = set(self._slots)
                pending_created = set(self._pending_created)
                self._timers.clear()
                self._heartbeats.clear()
                self._shutdown_threads = list(executions.values())
                self._shutdown_tasks = (
                    set(active) | set(executions) | set(queued)
                    | set(pending_created)
                )
                report: dict[str, Any] = {
                    "closed": False,
                    "store_closed": False,
                    "threads_joined": 0,
                    "orphans": [],
                    "queued_interrupted": [],
                    "pending_failed": [],
                    "pruned": None,
                }
                self._close_report = report
        finally:
            self._lock.release()
        if not owner:
            # Another caller owns shutdown. Wait for it instead of racing it
            # to the store; never close the database under that caller.
            self._close_done.wait(max(0.0, deadline - time.monotonic()))
            if not self._lock.acquire(
                timeout=max(0.0, deadline - time.monotonic())
            ):
                return {
                    "closed": self._closed,
                    "store_closed": self.store.closed,
                    "threads_joined": 0,
                    "orphans": ["manager-lock"],
                    "queued_interrupted": [],
                    "pending_failed": [],
                    "pruned": None,
                }
            try:
                return self._close_report_locked(close_store)
            finally:
                self._lock.release()
        try:
            for timer in timers:
                timer.cancel()
            for _thread, stop in heartbeats:
                stop.set()
            # A timer callback that already started is a manager-owned thread;
            # let it finish before any store write below and before close.
            timeouts_finished = self._timeouts_done.wait(
                max(0.0, deadline - time.monotonic())
            )
            # Tasks that never started cannot finish; record an outcome. The
            # store has its own lock; holding the manager lock across these
            # calls would make a second close() wait past its budget.
            for task_id in queued:
                try:
                    task = self.store.get_task(task_id)
                    if task is None or task.status in TERMINAL_STATUSES:
                        continue
                    self.store.finish_task(
                        task_id,
                        status=TaskStatus.INTERRUPTED,
                        event_type="manager_shutdown",
                        message=(
                            "the manager stopped before the task started; "
                            "it was not run"
                        ),
                        data={"status": TaskStatus.ASSIGNED.value},
                        completed_at=self.store._clock(),
                        error=("the manager stopped before the task started"),
                    )
                    if self._lock.acquire(
                        timeout=max(0.0, deadline - time.monotonic())
                    ):
                        try:
                            self._release(task_id)
                        finally:
                            self._lock.release()
                    report["queued_interrupted"].append(task_id)
                except Exception:  # noqa: BLE001 - shutdown keeps going
                    logger.warning(
                        "could not interrupt queued task %s",
                        task_id,
                        exc_info=True,
                    )
            # A task accepted but never submitted must not stay pending.
            for task_id in pending_created:
                try:
                    task = self.store.get_task(task_id)
                    if task is None or task.status is not TaskStatus.PENDING:
                        continue
                    self.store.finish_task(
                        task_id,
                        status=TaskStatus.FAILED,
                        event_type="manager_shutdown",
                        message=(
                            "the manager stopped before the task was "
                            "submitted; it was not run"
                        ),
                        data={"status": TaskStatus.PENDING.value},
                        completed_at=self.store._clock(),
                        error=(
                            "the manager stopped before the task was "
                            "submitted"
                        ),
                    )
                    report["pending_failed"].append(task_id)
                except Exception:  # noqa: BLE001 - shutdown keeps going
                    logger.warning(
                        "could not close pending task %s",
                        task_id,
                        exc_info=True,
                    )
            # Announce only tasks that are still active, then ask providers.
            cancellations: list[tuple[TaskWorker, str]] = []
            for task_id in sorted(active | set(executions)):
                task = self.store.get_task(task_id)
                if task is None or task.status in TERMINAL_STATUSES:
                    continue  # never describe finished work as active
                worker_id = task.worker_task_id or self._worker_ids.get(task_id)
                try:
                    self.store.append_event(
                        task_id,
                        "manager_shutdown",
                        message=_shutdown_message(task.status),
                        data={"status": task.status.value},
                    )
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "could not record shutdown for %s", task_id,
                        exc_info=True,
                    )
                if worker_id:
                    try:
                        worker = self.registry.get(task.provider)
                    except Exception:  # noqa: BLE001 - already gone
                        worker = None
                    if worker is not None:
                        cancellations.append((worker, worker_id))
            # Provider calls are external code and can block. Both cancel()
            # and close() run in their own threads so the budget still bounds
            # this call.
            cancel_thread = None
            if cancellations:
                cancel_thread = threading.Thread(
                    target=self._cancel_providers,
                    args=(cancellations,),
                    name="worker-provider-cancel",
                    daemon=True,
                )
                cancel_thread.start()
            registry_closer = threading.Thread(
                target=self._close_registry,
                name="worker-registry-close",
                daemon=True,
            )
            registry_closer.start()
            current = threading.current_thread()
            joinable = list(executions.values()) + finishing
            joinable.append(registry_closer)
            if cancel_thread is not None:
                joinable.append(cancel_thread)
            self._shutdown_threads = joinable
            for thread in joinable:
                if thread is current:
                    continue
                thread.join(max(0.0, deadline - time.monotonic()))
            # Drain provider callbacks that already passed the closing check.
            callbacks_finished = self._callbacks_done.wait(
                max(0.0, deadline - time.monotonic())
            )
            orphans = [
                thread for thread in joinable
                if thread is not current and thread.is_alive()
            ]
            self._orphans = [thread.name for thread in orphans]
            if not timeouts_finished:
                self._orphans.append("worker-timeout-callback")
            if not callbacks_finished:
                self._orphans.append("worker-callback")
            if registry_closer.is_alive() and not any(
                thread is registry_closer for thread in orphans
            ):
                self._orphans.append("worker-registry-close")
            if (
                cancel_thread is not None
                and cancel_thread.is_alive()
                and not any(thread is cancel_thread for thread in orphans)
            ):
                self._orphans.append("worker-provider-cancel")
            report["threads_joined"] = len(joinable) - len(orphans)
            report["orphans"] = list(self._orphans)
            if self._orphans:
                logger.error(
                    "worker manager closed with unfinished work (%s); the "
                    "task store stays open until it exits",
                    ", ".join(self._orphans),
                )
            else:
                # Nothing of ours still runs, so the old lease would only
                # block a new manager's immediate recovery. Release it and
                # leave the task non-terminal for real reconciliation.
                self._release_shutdown_leases()
            if close_store and not self._orphans:
                # Hold the admission lock so no late callback or admission
                # path can touch the database after it closes. The acquire is
                # bounded: an API read can hold the lock without being an
                # orphan, and that must not defeat the shutdown timeout either.
                if self._lock.acquire(
                    timeout=max(0.0, deadline - time.monotonic())
                ):
                    try:
                        try:
                            report["pruned"] = self.store.prune_history()
                        except Exception:  # noqa: BLE001 - retention cannot block
                            logger.warning(
                                "history pruning failed", exc_info=True
                            )
                        try:
                            self.store.close()
                            report["store_closed"] = True
                        except Exception:  # noqa: BLE001
                            logger.warning("store close failed", exc_info=True)
                    finally:
                        self._lock.release()
                else:
                    self._orphans.append("manager-lock")
                    report["orphans"] = list(self._orphans)
            return report
        finally:
            # The owner must publish completion even if a callback still holds
            # the lock across a slow store write. The flags and the event are
            # safe to set without it; admission is already closed.
            if self._lock.acquire(
                timeout=max(0.0, deadline - time.monotonic())
            ):
                try:
                    self._pending_created.clear()
                    self._closed = True
                    report["closed"] = True
                    self._close_done.set()
                finally:
                    self._lock.release()
            else:
                self._pending_created.clear()
                self._closed = True
                report["closed"] = True
                self._close_done.set()

    def _close_report_locked(self, close_store: bool) -> dict[str, Any]:
        """Report from a non-owner caller, closing a deferred store if safe."""
        live = [
            thread for thread in self._shutdown_threads if thread.is_alive()
        ]
        timeouts_running = not self._timeouts_done.is_set()
        callbacks_running = not self._callbacks_done.is_set()
        report = dict(self._close_report or {
            "closed": self._closed,
            "store_closed": self.store.closed,
            "threads_joined": 0,
            "orphans": [],
            "queued_interrupted": [],
            "pending_failed": [],
            "pruned": None,
        })
        orphans = [thread.name for thread in live]
        if timeouts_running:
            orphans.append("worker-timeout-callback")
        if callbacks_running:
            orphans.append("worker-callback")
        report["orphans"] = orphans
        if self._close_done.is_set() and not orphans:
            # The owner kept the store open for an orphan. Now that the orphan
            # has exited, its lease must not outlive the shutdown either.
            self._release_shutdown_leases()
        if (
            close_store
            and self._close_done.is_set()
            and not orphans
            and not self.store.closed
        ):
            try:
                report["pruned"] = self.store.prune_history()
            except Exception:  # noqa: BLE001
                logger.warning("history pruning failed", exc_info=True)
            try:
                self.store.close()
            except Exception:  # noqa: BLE001
                logger.warning("store close failed", exc_info=True)
        report["store_closed"] = self.store.closed
        report["closed"] = self._closed
        return report

    def _cancel_providers(self, jobs: list[tuple[TaskWorker, str]]) -> None:
        """Ask providers to stop without letting one hang the budget.

        The worker object is captured before the registry closes, so a
        concurrent ``close_all()`` cannot make the cancel disappear.
        """
        for worker, worker_id in jobs:
            try:
                worker.cancel(worker_id)
            except Exception:  # noqa: BLE001 - shutdown keeps going
                logger.debug(
                    "provider cancel failed during shutdown", exc_info=True
                )

    def _close_registry(self) -> None:
        """Close every provider without letting one hang the shutdown budget."""
        try:
            self.registry.close_all()
        except Exception:  # noqa: BLE001 - shutdown keeps going
            logger.warning("registry close failed", exc_info=True)

    def _release_shutdown_leases(self) -> None:
        """Drop this manager's leases once its work has stopped.

        A lease left on a non-terminal task would make the next manager treat
        the task as still owned and delay recovery until the TTL expired.
        """
        for task_id in sorted(self._shutdown_tasks):
            try:
                task = self.store.get_task(task_id)
                if task is None or task.status in TERMINAL_STATUSES:
                    continue
                if self.store.release_lease(
                    task_id, owner_id=self.instance_id
                ):
                    self.store.append_event(
                        task_id,
                        "lease_released",
                        message=(
                            "the manager released its lease on shutdown; "
                            "recovery can reconcile the task"
                        ),
                    )
            except Exception:  # noqa: BLE001 - shutdown keeps going
                logger.warning(
                    "could not release the lease for %s",
                    task_id,
                    exc_info=True,
                )

    def wait_for_orphans(self, timeout: float = 30.0) -> list[str]:
        """Join execution threads left over by a bounded ``close()``."""
        current = threading.current_thread()
        deadline = time.monotonic() + max(0.0, float(timeout))
        for thread in self._shutdown_threads:
            if thread is current:
                continue
            thread.join(max(0.0, deadline - time.monotonic()))
        self._timeouts_done.wait(max(0.0, deadline - time.monotonic()))
        self._callbacks_done.wait(max(0.0, deadline - time.monotonic()))
        self._orphans = [
            thread.name
            for thread in self._shutdown_threads
            if thread is not current and thread.is_alive()
        ]
        if not self._timeouts_done.is_set():
            self._orphans.append("worker-timeout-callback")
        if not self._callbacks_done.is_set():
            self._orphans.append("worker-callback")
        return list(self._orphans)

    @property
    def orphan_threads(self) -> list[str]:
        return list(self._orphans)

    def prune_history(self) -> dict[str, int]:
        """Apply the documented event-retention limits."""
        self._ensure_open()
        return self.store.prune_history()

    def _release(self, task_id: str) -> None:
        timer = self._timers.pop(task_id, None)
        if timer is not None:
            timer.cancel()
        heartbeat = self._heartbeats.pop(task_id, None)
        if heartbeat is not None:
            heartbeat[1].set()
        try:
            self.store.release_lease(task_id, owner_id=self.instance_id)
        except Exception:  # noqa: BLE001
            logger.debug("lease release failed for %s", task_id, exc_info=True)

    def __enter__(self) -> "WorkerManager":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def _task_metadata(metadata: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate and copy task metadata before it is stored.

    Every limit is checked on the Python object first, so a hostile value
    cannot reach ``json.dumps`` and raise an uncontrolled error. Only JSON
    values are accepted: objects with string keys, lists, strings, finite
    numbers, booleans and None.
    """
    if metadata is None:
        return {}
    if not isinstance(metadata, Mapping):
        raise WorkerError("task metadata must be an object")
    state: dict[str, Any] = {"nodes": 0, "active": set()}
    data = _clean_metadata(metadata, 0, state)
    try:
        payload = json.dumps(data, ensure_ascii=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise WorkerError(f"task metadata is not serialisable: {exc}") from exc
    if len(payload.encode("utf-8")) > MAX_METADATA_BYTES:
        raise WorkerError(
            f"task metadata is larger than {MAX_METADATA_BYTES} bytes"
        )
    return data


def _clean_metadata(value: Any, depth: int, state: dict[str, Any]) -> Any:
    """Copy one metadata value, enforcing every limit.

    ``state["active"]`` holds the ids of the containers on the current path,
    so a cycle is rejected instead of recursing forever. The depth limit keeps
    the recursion shallow enough that it cannot exhaust the stack.
    """
    state["nodes"] += 1
    if state["nodes"] > MAX_METADATA_NODES:
        raise WorkerError(
            f"task metadata has more than {MAX_METADATA_NODES} values"
        )
    if depth > MAX_METADATA_DEPTH:
        raise WorkerError(
            f"task metadata is nested deeper than {MAX_METADATA_DEPTH} levels"
        )
    if isinstance(value, Mapping):
        marker = id(value)
        if marker in state["active"]:
            raise WorkerError("task metadata contains a cycle")
        state["active"].add(marker)
        try:
            try:
                items = list(value.items())
            except Exception as exc:  # noqa: BLE001 - hostile Mapping
                raise WorkerError(
                    "task metadata object could not be read"
                ) from exc
            cleaned: dict[str, Any] = {}
            for key, item in items:
                if not isinstance(key, str):
                    raise WorkerError("task metadata keys must be strings")
                try:
                    key_length = len(key)
                except Exception as exc:  # noqa: BLE001 - hostile str subclass
                    raise WorkerError(
                        "task metadata key could not be read"
                    ) from exc
                if key_length > MAX_METADATA_KEY:
                    raise WorkerError(
                        "task metadata key is longer than "
                        f"{MAX_METADATA_KEY} characters"
                    )
                cleaned_value = _clean_metadata(item, depth + 1, state)
                try:
                    cleaned[key] = cleaned_value
                except Exception as exc:  # noqa: BLE001 - hostile key hash
                    raise WorkerError(
                        "task metadata key could not be stored"
                    ) from exc
            return cleaned
        finally:
            state["active"].discard(marker)
    if isinstance(value, (list, tuple)):
        marker = id(value)
        if marker in state["active"]:
            raise WorkerError("task metadata contains a cycle")
        state["active"].add(marker)
        try:
            try:
                values = list(value)
            except Exception as exc:  # noqa: BLE001 - hostile sequence
                raise WorkerError(
                    "task metadata list could not be read"
                ) from exc
            return [
                _clean_metadata(item, depth + 1, state) for item in values
            ]
        finally:
            state["active"].discard(marker)
    if isinstance(value, str):
        try:
            length = len(value)
        except Exception as exc:  # noqa: BLE001 - hostile str subclass
            raise WorkerError(
                "task metadata string could not be read"
            ) from exc
        if length > MAX_METADATA_STRING:
            raise WorkerError(
                "task metadata string is longer than "
                f"{MAX_METADATA_STRING} characters"
            )
        return value
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        try:
            finite = math.isfinite(value)
        except Exception as exc:  # noqa: BLE001 - hostile float subclass
            raise WorkerError(
                "task metadata number could not be read"
            ) from exc
        if not finite:
            raise WorkerError("task metadata contains a non-finite number")
        return value
    raise WorkerError(
        "task metadata contains an unsupported value of type "
        f"{type(value).__name__}"
    )


def _approval_id(task: TaskRecord) -> str | None:
    raw = (task.metadata or {}).get("approval_id")
    text = str(raw).strip() if raw else ""
    return text or None


def _approval_state(action: Any) -> str:
    """Classify a stored approval: approved, denied, expired or pending.

    Expiry comes from ``ApprovalStore.action_is_expired`` so the manager and
    the HTTP routes cannot disagree. A decision made after the TTL does not
    make an expired approval valid.
    """
    from ultron.tools.approval_store import action_is_expired

    if action_is_expired(action):
        return "expired"
    status = str(getattr(action, "status", "") or "").strip().lower()
    if status in {"approved", "executed"}:
        return "approved"
    if status in {"denied", "rejected"}:
        return "denied"
    if status == "expired":
        return "expired"
    return "pending"


def _shutdown_message(status: TaskStatus) -> str:
    if status is TaskStatus.RUNNING:
        return (
            "the manager stopped while the task was running; "
            "recovery will reconcile it"
        )
    if status is TaskStatus.CANCELLING:
        return (
            "the manager stopped while the task was stopping; "
            "recovery will reconcile it"
        )
    return (
        "the manager stopped before the task started; "
        "recovery will reconcile it"
    )


def _can_finish(current: TaskStatus, target: TaskStatus) -> bool:
    from ultron.workers.base import can_transition

    return target is current or can_transition(current, target)


def _provider_terminal_status(
    current: TaskStatus, target: TaskStatus
) -> TaskStatus | None:
    """Map a provider terminal event onto a legal transition, or None.

    A user cancellation always wins over a late completion. A reconciliation
    task may resolve to the reported outcome. Any other illegal move is a
    state conflict and writes no terminal event.
    """
    status = target
    if current is TaskStatus.CANCELLING and target is not TaskStatus.FAILED:
        status = TaskStatus.CANCELLED
    if not _can_finish(current, status):
        candidate = (
            TaskStatus.RECONCILIATION
            if current is TaskStatus.RECONCILIATION
            else status
        )
        if not _can_finish(current, candidate):
            return None
        status = candidate
    return status


def _finish_message(status: TaskStatus) -> str:
    return {
        TaskStatus.COMPLETED: "worker completed the task",
        TaskStatus.FAILED: "worker failed",
        TaskStatus.CANCELLED: "task cancelled",
        TaskStatus.INTERRUPTED: "task interrupted",
    }.get(status, status.value)


def _timeout_of(task: TaskRecord) -> float:
    raw = (task.metadata or {}).get("timeout_seconds")
    return float(raw) if isinstance(raw, (int, float)) and raw > 0 else float(
        DEFAULT_TASK_TIMEOUT
    )


def _user_error(exc: Exception) -> str:
    if isinstance(exc, WorkerError):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"


__all__ = [
    "DEFAULT_LEASE_TTL",
    "DEFAULT_SHUTDOWN_TIMEOUT",
    "DEFAULT_TASK_TIMEOUT",
    "MAX_DESCRIPTION",
    "MAX_METADATA_BYTES",
    "MAX_TITLE",
    "WorkerManager",
]
