"""SQLite persistence for CIM.

The database is the queue. A claim is a single conditional UPDATE, so two
processes cannot integrate the same change twice, and a restart can tell a
claimed change from a finished one.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from change_integration_manager.contracts import (
    ACTIVE,
    ChangeRecord,
    ChangeStatus,
)
from change_integration_manager.ports import PersistencePort

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS cim_changes (
        change_id   TEXT PRIMARY KEY,
        project_id  TEXT NOT NULL,
        status      TEXT NOT NULL,
        priority    INTEGER NOT NULL DEFAULT 0,
        record      TEXT NOT NULL,
        created_at  REAL NOT NULL,
        updated_at  REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cim_audit (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        change_id  TEXT NOT NULL,
        event      TEXT NOT NULL,
        data       TEXT NOT NULL DEFAULT '{}',
        timestamp  REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_cim_queue ON cim_changes "
    "(project_id, status, priority, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_cim_audit ON cim_audit (change_id, id)",
)

_UNFINISHED = (
    ChangeStatus.CHECKING.value,
    ChangeStatus.TESTING.value,
    ChangeStatus.REVIEW_PENDING.value,
    ChangeStatus.INTEGRATING.value,
    ChangeStatus.REVALIDATING.value,
    ChangeStatus.REVISION_IN_PROGRESS.value,
    ChangeStatus.AUTO_MERGE_READY.value,
)


def _json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return "{}"


class SqliteChangeStore(PersistencePort):
    """Durable change records and audit trail. Safe across threads."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = sqlite3.connect(
            self.path, check_same_thread=False, timeout=30.0
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            for statement in _SCHEMA:
                self._conn.execute(statement)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.commit()
                self._conn.close()
                self._conn = None

    def _execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        assert self._conn is not None, "the CIM store is closed"
        return self._conn.execute(sql, tuple(params))

    def _save_locked(self, record: ChangeRecord) -> None:
        payload = dict(record.to_dict())
        payload["patch"] = record.proposal.patch
        payload["schema"] = record.proposal.schema
        self._execute(
            "INSERT INTO cim_changes (change_id, project_id, status, priority, "
            "record, created_at, updated_at) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(change_id) DO UPDATE SET status=excluded.status, "
            "priority=excluded.priority, record=excluded.record, "
            "updated_at=excluded.updated_at",
            (
                record.change_id,
                record.project_id,
                record.status.value,
                record.priority,
                _json(payload),
                record.proposal.created_at,
                record.updated_at,
            ),
        )
        self._conn.commit()  # type: ignore[union-attr]

    def save(self, record: ChangeRecord) -> None:
        with self._lock:
            self._save_locked(record)

    def _row(self, row: sqlite3.Row) -> ChangeRecord:
        data = json.loads(row["record"])
        record = ChangeRecord.from_dict(data)
        record.status = ChangeStatus(row["status"])
        return record

    def load(self, change_id: str) -> ChangeRecord | None:
        with self._lock:
            row = self._execute(
                "SELECT * FROM cim_changes WHERE change_id = ?", (change_id,)
            ).fetchone()
        return self._row(row) if row else None

    def list(
        self,
        *,
        project_id: str | None = None,
        statuses: Sequence[str] | None = None,
        limit: int = 100,
    ) -> list[ChangeRecord]:
        limit = max(1, min(int(limit), 1000))
        clauses: list[str] = []
        params: list[Any] = []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if statuses:
            values = [str(item) for item in statuses]
            clauses.append(f"status IN ({','.join('?' for _ in values)})")
            params.extend(values)
        sql = "SELECT * FROM cim_changes"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY priority DESC, created_at ASC, change_id ASC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._execute(sql, params).fetchall()
        return [self._row(row) for row in rows]

    def claim_next(
        self, project_id: str, *, worker_id: str = "cim"
    ) -> ChangeRecord | None:
        """Atomically take the oldest queued change for one project."""
        now = time.time()
        with self._lock:
            row = self._execute(
                "SELECT change_id FROM cim_changes WHERE project_id = ? AND "
                "status = ? ORDER BY priority DESC, created_at ASC, change_id ASC "
                "LIMIT 1",
                (project_id, ChangeStatus.QUEUED.value),
            ).fetchone()
            if row is None:
                return None
            cursor = self._execute(
                "UPDATE cim_changes SET status = ?, updated_at = ? "
                "WHERE change_id = ? AND status = ?",
                (
                    ChangeStatus.CHECKING.value,
                    now,
                    row["change_id"],
                    ChangeStatus.QUEUED.value,
                ),
            )
            self._conn.commit()  # type: ignore[union-attr]
            if cursor.rowcount != 1:
                return None
            record = self.load(str(row["change_id"]))
        if record is not None:
            record.history.append(
                {
                    "from": ChangeStatus.QUEUED.value,
                    "to": ChangeStatus.CHECKING.value,
                    "reason": f"claimed by {worker_id}",
                    "at": now,
                }
            )
            record.updated_at = now
            self.save(record)
            self.append_audit(record.change_id, "claimed", {"worker_id": worker_id})
        return record

    def requeue_unfinished(self) -> list[ChangeRecord]:
        with self._lock:
            rows = self._execute(
                "SELECT * FROM cim_changes WHERE status IN ("
                + ",".join("?" for _ in _UNFINISHED)
                + ") ORDER BY created_at ASC",
                _UNFINISHED,
            ).fetchall()
            records: list[ChangeRecord] = []
            for row in rows:
                record = self._row(row)
                previous = record.status
                record.history.append(
                    {
                        "from": previous.value,
                        "to": ChangeStatus.QUEUED.value,
                        "reason": "recovered after a restart",
                        "at": time.time(),
                    }
                )
                record.status = ChangeStatus.QUEUED
                record.reason = "recovered after a restart"
                record.updated_at = time.time()
                self._save_locked(record)
                self.append_audit(
                    record.change_id,
                    "recovered",
                    {"previous_status": previous.value},
                )
                records.append(record)
        return records

    def append_audit(
        self, change_id: str, event: str, data: Mapping[str, Any] | None = None
    ) -> None:
        with self._lock:
            self._execute(
                "INSERT INTO cim_audit (change_id, event, data, timestamp) "
                "VALUES (?,?,?,?)",
                (change_id, event[:120], _json(dict(data or {})), time.time()),
            )
            self._conn.commit()  # type: ignore[union-attr]

    def audit(
        self, change_id: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 2000))
        sql = "SELECT * FROM cim_audit"
        params: list[Any] = []
        if change_id:
            sql += " WHERE change_id = ?"
            params.append(change_id)
        sql += " ORDER BY id ASC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._execute(sql, params).fetchall()
        return [
            {
                "change_id": row["change_id"],
                "event": row["event"],
                "data": json.loads(row["data"] or "{}"),
                "timestamp": float(row["timestamp"]),
            }
            for row in rows
        ]

    def counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._execute(
                "SELECT status, COUNT(*) AS n FROM cim_changes GROUP BY status"
            ).fetchall()
        return {row["status"]: int(row["n"]) for row in rows}

    def active_count(self, project_id: str | None = None) -> int:
        values = [status.value for status in ACTIVE]
        sql = (
            "SELECT COUNT(*) AS n FROM cim_changes WHERE status IN ("
            + ",".join("?" for _ in values)
            + ")"
        )
        params: list[Any] = list(values)
        if project_id:
            sql += " AND project_id = ?"
            params.append(project_id)
        with self._lock:
            row = self._execute(sql, params).fetchone()
        return int(row["n"]) if row else 0


__all__ = ["SqliteChangeStore"]
