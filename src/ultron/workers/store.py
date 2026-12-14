"""SQLite persistence for worker tasks, append-only events and leases.

OpenUltron owns the authoritative task state. The schema is created with
``IF NOT EXISTS`` and tracked with ``PRAGMA user_version`` so an older database
keeps working. No existing OpenUltron table is changed.

Retention: task rows, results and leases are durable and are never deleted by
retention. :meth:`WorkerStore.prune_history` caps only the append-only event
log of a resolved task (default 2000 events, newest 200 plus the first kept).
Tasks that are active, or that still wait for a review decision, are skipped.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from ultron.core.paths import get_config_dir
from ultron.workers.base import (
    TERMINAL_STATUSES,
    InvalidTransition,
    ReviewStatus,
    TaskNotFound,
    TaskStatus,
    ensure_transition,
)

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 4

# Retention policy for append-only event history. Task rows, results and
# leases are never deleted here; only the event log of a resolved task is
# capped. Tasks that still await a review keep every event, and a task's first
# event is always kept as the start of its history.
DEFAULT_MAX_EVENTS_PER_TASK = 2000
DEFAULT_KEEP_RECENT_EVENTS = 200

_CREATE_TASKS = """
CREATE TABLE IF NOT EXISTS worker_tasks (
    id                  TEXT PRIMARY KEY,
    title               TEXT NOT NULL,
    description         TEXT NOT NULL DEFAULT '',
    provider            TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'pending',
    review_status       TEXT NOT NULL DEFAULT 'not_required',
    progress            REAL NOT NULL DEFAULT 0,
    priority            INTEGER NOT NULL DEFAULT 0,
    project_path        TEXT NOT NULL DEFAULT '',
    worker_task_id      TEXT,
    execution_identity  TEXT,
    created_at          REAL NOT NULL,
    updated_at          REAL NOT NULL,
    started_at          REAL,
    completed_at        REAL,
    result              TEXT,
    result_retrieved_at REAL,
    error               TEXT,
    metadata            TEXT NOT NULL DEFAULT '{}'
)
"""

_CREATE_EVENTS = """
CREATE TABLE IF NOT EXISTS worker_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL,
    event_type  TEXT NOT NULL,
    timestamp   REAL NOT NULL,
    message     TEXT NOT NULL DEFAULT '',
    data        TEXT NOT NULL DEFAULT '{}'
)
"""

_CREATE_MESSAGES = """
CREATE TABLE IF NOT EXISTS worker_messages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      TEXT NOT NULL,
    request_id   TEXT NOT NULL,
    message_type TEXT NOT NULL,
    worker_id    TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'pending',
    payload      TEXT NOT NULL DEFAULT '{}',
    response     TEXT,
    summary      TEXT NOT NULL DEFAULT '',
    created_at   REAL NOT NULL,
    updated_at   REAL NOT NULL,
    UNIQUE (task_id, request_id)
)
"""

_CREATE_LEASES = """
CREATE TABLE IF NOT EXISTS worker_leases (
    id           TEXT PRIMARY KEY,
    task_id      TEXT NOT NULL UNIQUE,
    worker_id    TEXT NOT NULL,
    owner_id     TEXT NOT NULL,
    acquired_at  REAL NOT NULL,
    expires_at   REAL NOT NULL,
    heartbeat_at REAL NOT NULL
)
"""

_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_worker_tasks_status "
    "ON worker_tasks (status, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_worker_events_task "
    "ON worker_events (task_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_worker_leases_expiry "
    "ON worker_leases (expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_worker_messages_task "
    "ON worker_messages (task_id, id)",
)

_ALLOWED_UPDATES = frozenset(
    {
        "title",
        "description",
        "provider",
        "status",
        "review_status",
        "progress",
        "priority",
        "project_path",
        "worker_task_id",
        "execution_identity",
        "started_at",
        "completed_at",
        "result",
        "result_retrieved_at",
        "error",
        "metadata",
    }
)


def _json(value: Any, default: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return json.dumps(default)


def _loads(value: Any, default: Any) -> Any:
    if value in (None, ""):
        return default
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return default
    return parsed


def _status(value: Any) -> TaskStatus:
    try:
        return TaskStatus(str(value))
    except ValueError:
        return TaskStatus.RECONCILIATION


def _review(value: Any) -> ReviewStatus:
    try:
        return ReviewStatus(str(value))
    except ValueError:
        return ReviewStatus.NOT_REQUIRED


@dataclass
class TaskRecord:
    """One persisted task row."""

    id: str
    title: str
    description: str
    provider: str
    status: TaskStatus
    review_status: ReviewStatus
    priority: int
    project_path: str
    worker_task_id: str | None
    created_at: float
    updated_at: float
    progress: float = 0.0
    started_at: float | None = None
    completed_at: float | None = None
    result: dict[str, Any] | None = None
    result_retrieved_at: float | None = None
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    execution_identity: dict[str, Any] | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "TaskRecord":
        result = _loads(row["result"], None)
        return cls(
            id=row["id"],
            title=row["title"],
            description=row["description"] or "",
            provider=row["provider"],
            status=_status(row["status"]),
            review_status=_review(row["review_status"]),
            progress=float(row["progress"] or 0.0),
            priority=int(row["priority"] or 0),
            project_path=row["project_path"] or "",
            worker_task_id=row["worker_task_id"],
            execution_identity=_loads(row["execution_identity"], None),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            started_at=row["started_at"],
            completed_at=row["completed_at"],
            result=result if isinstance(result, dict) else None,
            result_retrieved_at=row["result_retrieved_at"],
            error=row["error"],
            metadata=_loads(row["metadata"], {}) or {},
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "provider": self.provider,
            "status": self.status.value,
            "review_status": self.review_status.value,
            "progress": self.progress,
            "priority": self.priority,
            "project_path": self.project_path,
            "worker_task_id": self.worker_task_id,
            "execution_identity": self.execution_identity,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "result": self.result,
            "result_retrieved_at": self.result_retrieved_at,
            "error": self.error,
            "metadata": self.metadata,
        }


@dataclass
class LeaseRecord:
    id: str
    task_id: str
    worker_id: str
    owner_id: str
    acquired_at: float
    expires_at: float
    heartbeat_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "task_id": self.task_id,
            "worker_id": self.worker_id,
            "owner_id": self.owner_id,
            "acquired_at": self.acquired_at,
            "expires_at": self.expires_at,
            "heartbeat_at": self.heartbeat_at,
        }

    def is_expired(self, now: float | None = None) -> bool:
        return self.expires_at <= (now if now is not None else time.time())


class WorkerStore:
    """SQLite-backed task, event and lease store.

    A single connection is shared by manager and worker threads; every public
    method takes the same re-entrant lock.
    """

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if db_path is None:
            db_path = get_config_dir() / "workers.db"
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(
            self.db_path, check_same_thread=False, timeout=15.0
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=15000")
        self._create_schema()

    # -- schema ---------------------------------------------------------
    def _create_schema(self) -> None:
        with self._lock:
            self._conn.execute(_CREATE_TASKS)
            self._conn.execute(_CREATE_EVENTS)
            self._conn.execute(_CREATE_LEASES)
            self._conn.execute(_CREATE_MESSAGES)
            for statement in _INDEXES:
                self._conn.execute(statement)
            version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
            if version < 2:
                # v1 databases predate the progress column.
                try:
                    self._conn.execute(
                        "ALTER TABLE worker_tasks ADD COLUMN progress REAL"
                        " NOT NULL DEFAULT 0"
                    )
                except sqlite3.OperationalError:
                    pass  # fresh database already has it
            if version < 3:
                # v2 databases predate the execution identity column.
                try:
                    self._conn.execute(
                        "ALTER TABLE worker_tasks ADD COLUMN execution_identity TEXT"
                    )
                except sqlite3.OperationalError:
                    pass  # fresh database already has it
            if version < SCHEMA_VERSION:
                self._conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            self._conn.commit()

    def close(self) -> None:
        """Close the connection. Idempotent: a second call does nothing."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._conn.close()

    @property
    def closed(self) -> bool:
        return self._closed

    # -- tasks ----------------------------------------------------------
    def create_task(
        self,
        *,
        title: str,
        description: str = "",
        provider: str,
        priority: int = 0,
        project_path: str = "",
        task_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        review_required: bool = True,
    ) -> TaskRecord:
        now = self._clock()
        task_id = task_id or f"task-{uuid.uuid4().hex[:12]}"
        review = (
            ReviewStatus.REVIEW_REQUIRED
            if review_required
            else ReviewStatus.NOT_REQUIRED
        )
        with self._lock:
            self._conn.execute(
                "INSERT INTO worker_tasks (id, title, description, provider,"
                " status, review_status, priority, project_path, created_at,"
                " updated_at, metadata) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    title,
                    description,
                    provider,
                    TaskStatus.PENDING.value,
                    review.value,
                    int(priority),
                    project_path,
                    now,
                    now,
                    _json(dict(metadata or {}), {}),
                ),
            )
            self._conn.commit()
        task = self.get_task(task_id)
        assert task is not None
        return task

    def get_task(self, task_id: str) -> TaskRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM worker_tasks WHERE id = ?", (task_id,)
            ).fetchone()
        return TaskRecord.from_row(row) if row else None

    def require_task(self, task_id: str) -> TaskRecord:
        task = self.get_task(task_id)
        if task is None:
            raise TaskNotFound(f"unknown worker task {task_id}")
        return task

    def list_tasks(
        self,
        *,
        status: TaskStatus | str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[TaskRecord]:
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        with self._lock:
            if status is None:
                rows = self._conn.execute(
                    "SELECT * FROM worker_tasks ORDER BY created_at DESC, id DESC"
                    " LIMIT ? OFFSET ?",
                    (limit, offset),
                ).fetchall()
            else:
                value = status.value if isinstance(status, TaskStatus) else str(status)
                rows = self._conn.execute(
                    "SELECT * FROM worker_tasks WHERE status = ?"
                    " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                    (value, limit, offset),
                ).fetchall()
        return [TaskRecord.from_row(row) for row in rows]

    def _normalise_update(self, fields: Mapping[str, Any]) -> dict[str, Any]:
        unknown = set(fields) - _ALLOWED_UPDATES
        if unknown:
            raise ValueError(f"unknown task fields: {sorted(unknown)}")
        allowed = dict(fields)
        if "status" in allowed:
            target = (
                allowed["status"]
                if isinstance(allowed["status"], TaskStatus)
                else TaskStatus(str(allowed["status"]))
            )
            allowed["status"] = target.value
        if "review_status" in allowed:
            review = (
                allowed["review_status"]
                if isinstance(allowed["review_status"], ReviewStatus)
                else ReviewStatus(str(allowed["review_status"]))
            )
            allowed["review_status"] = review.value
        if "result" in allowed:
            allowed["result"] = (
                None
                if allowed["result"] is None
                else _json(allowed["result"], None)
            )
        if "execution_identity" in allowed:
            allowed["execution_identity"] = (
                None
                if allowed["execution_identity"] is None
                else _json(dict(allowed["execution_identity"] or {}), None)
            )
        if "metadata" in allowed:
            allowed["metadata"] = _json(dict(allowed["metadata"] or {}), {})
        return allowed

    def _update_locked(
        self,
        task_id: str,
        fields: Mapping[str, Any],
        *,
        enforce_transition: bool = True,
    ) -> None:
        """Apply one task update inside the caller's transaction."""
        allowed = self._normalise_update(fields)
        row = self._conn.execute(
            "SELECT * FROM worker_tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            raise TaskNotFound(f"unknown worker task {task_id}")
        current = TaskRecord.from_row(row)
        if "status" in allowed:
            target = TaskStatus(allowed["status"])
            if enforce_transition and target is not current.status:
                ensure_transition(current.status, target)
        columns = ", ".join(f"{name} = ?" for name in allowed)
        values = list(allowed.values())
        self._conn.execute(
            f"UPDATE worker_tasks SET {columns}, updated_at = ? WHERE id = ?",
            (*values, self._clock(), task_id),
        )

    def update_task(
        self,
        task_id: str,
        *,
        enforce_transition: bool = True,
        **fields: Any,
    ) -> TaskRecord:
        with self._lock:
            self._update_locked(
                task_id, fields, enforce_transition=enforce_transition
            )
            self._conn.commit()
        return self.require_task(task_id)

    def finish_task(
        self,
        task_id: str,
        *,
        status: TaskStatus | str,
        event_type: str,
        message: str = "",
        data: Mapping[str, Any] | None = None,
        enforce_transition: bool = True,
        **fields: Any,
    ) -> TaskRecord:
        """Set a terminal state and append its event in one transaction.

        The row update and the event insert share one commit: a crash leaves
        either both durable or neither. Terminal state can therefore never
        exist without the event history that explains it.
        """
        update = dict(fields)
        target = status if isinstance(status, TaskStatus) else TaskStatus(str(status))
        update["status"] = target
        with self._lock:
            # BEGIN IMMEDIATE serialises the read-then-write with every other
            # connection on the database, so two stores cannot both append a
            # terminal event for the same row.
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM worker_tasks WHERE id = ?", (task_id,)
                ).fetchone()
                if row is None:
                    raise TaskNotFound(f"unknown worker task {task_id}")
                current = TaskRecord.from_row(row)
                if current.status in TERMINAL_STATUSES:
                    # A repeated terminal call is idempotent: no second event
                    # and no rewrite. A different target is a conflict.
                    self._conn.commit()
                    if target is current.status:
                        return current
                    raise InvalidTransition(
                        f"cannot change task status from {current.status.value} "
                        f"to {target.value}"
                    )
                self._update_locked(
                    task_id, update, enforce_transition=enforce_transition
                )
                self._insert_event_locked(
                    task_id, event_type, message=message, data=data
                )
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise
        return self.require_task(task_id)

    def mark_result_retrieved(self, task_id: str, *, at: float | None = None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE worker_tasks SET result_retrieved_at = ?, updated_at = ?"
                " WHERE id = ?",
                (at if at is not None else self._clock(), self._clock(), task_id),
            )
            self._conn.commit()

    def recovery_candidates(self) -> list[TaskRecord]:
        """Non-terminal tasks, oldest first. Read-only."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM worker_tasks WHERE status NOT IN"
                " ('completed', 'failed', 'cancelled', 'interrupted')"
                " ORDER BY created_at ASC, id ASC"
            ).fetchall()
        return [TaskRecord.from_row(row) for row in rows]

    # -- events ---------------------------------------------------------
    def append_event(
        self,
        task_id: str,
        event_type: str,
        *,
        message: str = "",
        data: Mapping[str, Any] | None = None,
    ) -> int:
        with self._lock:
            new_id = self._insert_event_locked(
                task_id, event_type, message=message, data=data
            )
            self._conn.commit()
            return new_id

    def _insert_event_locked(
        self,
        task_id: str,
        event_type: str,
        *,
        message: str = "",
        data: Mapping[str, Any] | None = None,
    ) -> int:
        """Insert one event inside the caller's transaction."""
        cursor = self._conn.execute(
            "INSERT INTO worker_events (task_id, event_type, timestamp,"
            " message, data) VALUES (?, ?, ?, ?, ?)",
            (
                task_id,
                event_type,
                self._clock(),
                message,
                _json(dict(data or {}), {}),
            ),
        )
        return int(cursor.lastrowid or 0)

    def list_events(
        self, task_id: str, *, after_id: int = 0, limit: int = 500
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 2000))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM worker_events WHERE task_id = ? AND id > ?"
                " ORDER BY id ASC LIMIT ?",
                (task_id, int(after_id), limit),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "task_id": row["task_id"],
                "event_type": row["event_type"],
                "timestamp": row["timestamp"],
                "message": row["message"],
                "data": _loads(row["data"], {}),
            }
            for row in rows
        ]

    def prune_history(
        self,
        *,
        max_events_per_task: int = DEFAULT_MAX_EVENTS_PER_TASK,
        keep_recent_events: int = DEFAULT_KEEP_RECENT_EVENTS,
    ) -> dict[str, int]:
        """Cap the event log of resolved tasks.

        Only terminal tasks whose review is already settled are pruned. Each
        keeps its newest ``keep_recent_events`` events plus its first event.
        A ``history_pruned`` event records what was removed. Task rows,
        results and approval references are untouched.
        """
        maximum = max(2, int(max_events_per_task))
        keep = max(1, min(int(keep_recent_events), maximum - 1))
        removed_total = 0
        pruned_tasks = 0
        with self._lock:
            rows = self._conn.execute(
                "SELECT e.task_id AS task_id, COUNT(*) AS total"
                " FROM worker_events e JOIN worker_tasks t ON t.id = e.task_id"
                " WHERE t.status IN ('completed', 'failed', 'cancelled',"
                " 'interrupted') AND t.review_status != 'review_required'"
                " GROUP BY e.task_id HAVING COUNT(*) > ?",
                (maximum,),
            ).fetchall()
            for row in rows:
                task_id = row["task_id"]
                boundary = self._conn.execute(
                    "SELECT id FROM worker_events WHERE task_id = ?"
                    " ORDER BY id DESC LIMIT 1 OFFSET ?",
                    (task_id, keep - 1),
                ).fetchone()
                first = self._conn.execute(
                    "SELECT MIN(id) AS first FROM worker_events WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                if boundary is None or first is None:
                    continue
                cursor = self._conn.execute(
                    "DELETE FROM worker_events WHERE task_id = ? AND id < ?"
                    " AND id != ?",
                    (task_id, int(boundary["id"]), int(first["first"])),
                )
                removed = int(cursor.rowcount or 0)
                if removed <= 0:
                    continue
                self._conn.execute(
                    "INSERT INTO worker_events (task_id, event_type, timestamp,"
                    " message, data) VALUES (?, ?, ?, ?, ?)",
                    (
                        task_id,
                        "history_pruned",
                        self._clock(),
                        f"removed {removed} older events; kept the newest "
                        f"{keep} and the first",
                        _json({"removed": removed, "kept_recent": keep}, {}),
                    ),
                )
                removed_total += removed
                pruned_tasks += 1
            self._conn.commit()
        return {"tasks_pruned": pruned_tasks, "events_removed": removed_total}

    def latest_event(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM worker_events WHERE task_id = ?"
                " ORDER BY id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"],
            "task_id": row["task_id"],
            "event_type": row["event_type"],
            "timestamp": row["timestamp"],
            "message": row["message"],
            "data": _loads(row["data"], {}),
        }

    # -- protocol messages ----------------------------------------------
    def reserve_worker_message(
        self,
        task_id: str,
        *,
        request_id: str,
        message_type: str,
        worker_id: str = "",
        payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Claim one request id, or return the record that already owns it.

        The insert happens before the message is handled, so two concurrent
        deliveries of one request can never both execute its action. A
        duplicate that is still in flight returns a ``pending`` record.
        """
        now = self._clock()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM worker_messages WHERE task_id = ?"
                " AND request_id = ?",
                (task_id, request_id),
            ).fetchone()
            if row is not None:
                return _message_row(row)
            try:
                self._conn.execute(
                    "INSERT INTO worker_messages (task_id, request_id,"
                    " message_type, worker_id, status, payload, created_at,"
                    " updated_at) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)",
                    (
                        task_id,
                        request_id,
                        message_type,
                        worker_id,
                        _json(dict(payload or {}), {}),
                        now,
                        now,
                    ),
                )
                self._conn.commit()
                return None
            except sqlite3.IntegrityError:
                self._conn.rollback()
                row = self._conn.execute(
                    "SELECT * FROM worker_messages WHERE task_id = ?"
                    " AND request_id = ?",
                    (task_id, request_id),
                ).fetchone()
                if row is None:
                    raise
                return _message_row(row)

    def complete_worker_message(
        self,
        task_id: str,
        request_id: str,
        *,
        status: str,
        response: Mapping[str, Any] | None = None,
        summary: str = "",
    ) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE worker_messages SET status = ?, response = ?,"
                " summary = ?, updated_at = ? WHERE task_id = ? AND request_id = ?",
                (
                    status,
                    None if response is None else _json(dict(response), {}),
                    summary[:500],
                    self._clock(),
                    task_id,
                    request_id,
                ),
            )
            self._conn.commit()

    def get_worker_message(
        self, task_id: str, request_id: str
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM worker_messages WHERE task_id = ?"
                " AND request_id = ?",
                (task_id, request_id),
            ).fetchone()
        return _message_row(row) if row is not None else None

    def list_worker_messages(
        self, task_id: str, *, limit: int = 200
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 1000))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM worker_messages WHERE task_id = ?"
                " ORDER BY id ASC LIMIT ?",
                (task_id, limit),
            ).fetchall()
        return [_message_row(row) for row in rows]

    def count_worker_messages(
        self, task_id: str, *, message_types: list[str] | None = None
    ) -> int:
        with self._lock:
            if message_types:
                placeholders = ", ".join("?" for _ in message_types)
                row = self._conn.execute(
                    f"SELECT COUNT(*) FROM worker_messages WHERE task_id = ?"
                    f" AND message_type IN ({placeholders})",
                    (task_id, *message_types),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM worker_messages WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
        return int(row[0] if row else 0)

    def has_response_id(self, task_id: str, response_id: str) -> bool:
        """True when OpenUltron sent this ``resp-...`` id for the task."""
        prefix = "resp-"
        if not response_id.startswith(prefix):
            return False
        request_id = response_id[len(prefix):]
        return self.get_worker_message(task_id, request_id) is not None

    # -- leases ---------------------------------------------------------
    def get_lease(self, task_id: str) -> LeaseRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM worker_leases WHERE task_id = ?", (task_id,)
            ).fetchone()
        return _lease(row) if row else None

    def acquire_lease(
        self,
        task_id: str,
        *,
        worker_id: str,
        owner_id: str,
        ttl_seconds: float,
    ) -> LeaseRecord | None:
        """Atomically take the task lease.

        ``None`` means a live lease owned by someone else exists. Expired
        leases are removed first, inside the same write transaction.
        """
        now = self._clock()
        ttl = max(1.0, float(ttl_seconds))
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "DELETE FROM worker_leases WHERE task_id = ? AND expires_at <= ?",
                    (task_id, now),
                )
                existing = self._conn.execute(
                    "SELECT * FROM worker_leases WHERE task_id = ?", (task_id,)
                ).fetchone()
                if existing is not None:
                    self._conn.commit()
                    return None
                lease = LeaseRecord(
                    id=f"lease-{uuid.uuid4().hex[:12]}",
                    task_id=task_id,
                    worker_id=worker_id,
                    owner_id=owner_id,
                    acquired_at=now,
                    expires_at=now + ttl,
                    heartbeat_at=now,
                )
                self._conn.execute(
                    "INSERT INTO worker_leases (id, task_id, worker_id, owner_id,"
                    " acquired_at, expires_at, heartbeat_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        lease.id,
                        lease.task_id,
                        lease.worker_id,
                        lease.owner_id,
                        lease.acquired_at,
                        lease.expires_at,
                        lease.heartbeat_at,
                    ),
                )
                self._conn.commit()
                return lease
            except Exception:
                self._conn.rollback()
                raise

    def heartbeat_lease(
        self, task_id: str, *, owner_id: str, ttl_seconds: float
    ) -> bool:
        now = self._clock()
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE worker_leases SET heartbeat_at = ?, expires_at = ?"
                " WHERE task_id = ? AND owner_id = ?",
                (now, now + max(1.0, float(ttl_seconds)), task_id, owner_id),
            )
            self._conn.commit()
            return cursor.rowcount == 1

    def release_lease(self, task_id: str, *, owner_id: str) -> bool:
        """Release only this owner's lease. Another owner's lease is kept."""
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM worker_leases WHERE task_id = ? AND owner_id = ?",
                (task_id, owner_id),
            )
            self._conn.commit()
            return cursor.rowcount == 1

    def sweep_expired_leases(self) -> int:
        now = self._clock()
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM worker_leases WHERE expires_at <= ?", (now,)
            )
            self._conn.commit()
            return cursor.rowcount

    def active_leases(self) -> list[LeaseRecord]:
        now = self._clock()
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM worker_leases WHERE expires_at > ?"
                " ORDER BY acquired_at ASC",
                (now,),
            ).fetchall()
        return [_lease(row) for row in rows]


def _message_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "task_id": row["task_id"],
        "request_id": row["request_id"],
        "message_type": row["message_type"],
        "worker_id": row["worker_id"],
        "status": row["status"],
        "payload": _loads(row["payload"], {}),
        "response": _loads(row["response"], None),
        "summary": row["summary"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _lease(row: sqlite3.Row) -> LeaseRecord:
    return LeaseRecord(
        id=row["id"],
        task_id=row["task_id"],
        worker_id=row["worker_id"],
        owner_id=row["owner_id"],
        acquired_at=float(row["acquired_at"]),
        expires_at=float(row["expires_at"]),
        heartbeat_at=float(row["heartbeat_at"]),
    )


__all__ = [
    "DEFAULT_KEEP_RECENT_EVENTS",
    "DEFAULT_MAX_EVENTS_PER_TASK",
    "LeaseRecord",
    "SCHEMA_VERSION",
    "TaskRecord",
    "WorkerStore",
]
