"""SQLite audit and idempotency records for the service broker.

The broker keeps its own small database because its records are about external
operations, not worker task state. Task-facing events still go to the worker
event log through the protocol layer. Nothing here is ever deleted
automatically; the audit table is the record of what was attempted.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Mapping

from ultron.core.paths import get_config_dir

SCHEMA_VERSION = 1

_CREATE_AUDIT = """
CREATE TABLE IF NOT EXISTS broker_audit (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp       REAL NOT NULL,
    service         TEXT NOT NULL,
    operation       TEXT NOT NULL,
    access          TEXT NOT NULL DEFAULT '',
    actor           TEXT NOT NULL DEFAULT '',
    task_id         TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL,
    error_code      TEXT NOT NULL DEFAULT '',
    payload_hash    TEXT NOT NULL DEFAULT '',
    approval_id     TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT NOT NULL DEFAULT '',
    duration_ms     REAL NOT NULL DEFAULT 0,
    detail          TEXT NOT NULL DEFAULT '{}'
)
"""

_CREATE_IDEMPOTENCY = """
CREATE TABLE IF NOT EXISTS broker_idempotency (
    key          TEXT PRIMARY KEY,
    service      TEXT NOT NULL,
    operation    TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    status       TEXT NOT NULL,
    result       TEXT,
    error_code   TEXT NOT NULL DEFAULT '',
    error        TEXT NOT NULL DEFAULT '',
    created_at   REAL NOT NULL,
    updated_at   REAL NOT NULL
)
"""

_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_broker_audit_task "
    "ON broker_audit (task_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_broker_audit_time "
    "ON broker_audit (timestamp)",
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
        return json.loads(value)
    except (TypeError, ValueError):
        return default


class BrokerStore:
    """Audit log plus idempotency state. One connection, one lock."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        clock=time.time,
    ) -> None:
        if db_path is None:
            db_path = get_config_dir() / "broker.db"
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
        self._conn.execute("PRAGMA busy_timeout=15000")
        self._conn.execute(_CREATE_AUDIT)
        self._conn.execute(_CREATE_IDEMPOTENCY)
        for statement in _INDEXES:
            self._conn.execute(statement)
        version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
        if version < SCHEMA_VERSION:
            self._conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        self._conn.commit()

    # -- audit -----------------------------------------------------------
    def record(
        self,
        *,
        service: str,
        operation: str,
        status: str,
        access: str = "",
        actor: str = "",
        task_id: str = "",
        error_code: str = "",
        payload_hash: str = "",
        approval_id: str = "",
        idempotency_key: str = "",
        duration_ms: float = 0.0,
        detail: Mapping[str, Any] | None = None,
    ) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO broker_audit (timestamp, service, operation,"
                " access, actor, task_id, status, error_code, payload_hash,"
                " approval_id, idempotency_key, duration_ms, detail)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    self._clock(),
                    service,
                    operation,
                    access,
                    actor,
                    task_id,
                    status,
                    error_code,
                    payload_hash,
                    approval_id,
                    idempotency_key,
                    float(duration_ms),
                    _json(dict(detail or {}), {}),
                ),
            )
            self._conn.commit()
            return int(cursor.lastrowid or 0)

    def list_audit(
        self, *, limit: int = 100, task_id: str | None = None
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        with self._lock:
            if task_id:
                rows = self._conn.execute(
                    "SELECT * FROM broker_audit WHERE task_id = ?"
                    " ORDER BY id DESC LIMIT ?",
                    (task_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM broker_audit ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [
            {
                "id": row["id"],
                "timestamp": row["timestamp"],
                "service": row["service"],
                "operation": row["operation"],
                "access": row["access"],
                "actor": row["actor"],
                "task_id": row["task_id"],
                "status": row["status"],
                "error_code": row["error_code"],
                "payload_hash": row["payload_hash"],
                "approval_id": row["approval_id"],
                "idempotency_key": row["idempotency_key"],
                "duration_ms": row["duration_ms"],
                "detail": _loads(row["detail"], {}),
            }
            for row in rows
        ]

    # -- idempotency -----------------------------------------------------
    def begin(
        self,
        key: str,
        *,
        service: str,
        operation: str,
        payload_hash: str,
    ) -> dict[str, Any] | None:
        """Claim one key. Returns the existing record when it exists.

        The insert is serialized by ``BEGIN IMMEDIATE`` so two callers cannot
        both claim the key. The caller compares the stored payload hash.
        """
        now = self._clock()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM broker_idempotency WHERE key = ?", (key,)
                ).fetchone()
                if row is not None:
                    self._conn.commit()
                    return self._row(row)
                self._conn.execute(
                    "INSERT INTO broker_idempotency (key, service, operation,"
                    " payload_hash, status, result, error_code, error,"
                    " created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, 'pending', NULL, '', '', ?, ?)",
                    (key, service, operation, payload_hash, now, now),
                )
                self._conn.commit()
                return None
            except BaseException:
                self._conn.rollback()
                raise

    def finish(
        self, key: str, *, status: str, result: Any = None, error: str = ""
    ) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE broker_idempotency SET status = ?, result = ?,"
                " error = ?, updated_at = ? WHERE key = ?",
                (status, _json(result, None), error, self._clock(), key),
            )
            self._conn.commit()

    def fail(
        self, key: str, *, error_code: str, error: str, status: str = "failed"
    ) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE broker_idempotency SET status = ?, error_code = ?,"
                " error = ?, updated_at = ? WHERE key = ?",
                (status, error_code, error, self._clock(), key),
            )
            self._conn.commit()

    def get(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM broker_idempotency WHERE key = ?", (key,)
            ).fetchone()
        return self._row(row) if row is not None else None

    def prune(self, *, older_than_seconds: float = 7 * 24 * 3600) -> int:
        """Keep the audit log; forget only very old *successful* claims."""
        cutoff = self._clock() - float(older_than_seconds)
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM broker_idempotency WHERE status = 'ok'"
                " AND updated_at < ?",
                (cutoff,),
            )
            self._conn.commit()
            return int(cursor.rowcount or 0)

    def _row(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "key": row["key"],
            "service": row["service"],
            "operation": row["operation"],
            "payload_hash": row["payload_hash"],
            "status": row["status"],
            "result": _loads(row["result"], None),
            "error_code": row["error_code"],
            "error": row["error"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._conn.close()

    @property
    def closed(self) -> bool:
        return self._closed


__all__ = ["BrokerStore", "SCHEMA_VERSION"]
