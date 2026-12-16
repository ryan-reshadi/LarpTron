"""Durable store for OpenUltron conversations, Work Items, Agent Runs and audit.

One SQLite file, written in WAL mode, with version-guarded updates and an
append-only audit log. Work Items are the unified tracked record; an Agent Run
is one execution of a runnable Work Item. Internal plan steps stay in the
``tasks`` table and are never exposed as Work Items.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

from ultron.orchestrator.models import (
    AgentSession,
    Conversation,
    InvalidState,
    Message,
    MessageState,
    Mission,
    MissionState,
    NotFound,
    ProjectChange,
    QueueItem,
    SessionState,
    StaleVersion,
    Task,
    TaskState,
    WorkItem,
    ensure_message_move,
    ensure_mission_move,
    ensure_task_move,
    new_id,
)
from ultron.orchestrator.work_queue import read_work_queue

SCHEMA_VERSION = 4
DEFAULT_PAGE = 100
MAX_PAGE = 500


_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version     INTEGER PRIMARY KEY,
        applied_at  REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS conversations (
        conversation_id TEXT PRIMARY KEY,
        title           TEXT NOT NULL DEFAULT '',
        profile         TEXT NOT NULL DEFAULT 'local',
        project_path    TEXT NOT NULL DEFAULT '',
        status          TEXT NOT NULL DEFAULT 'active',
        revision        INTEGER NOT NULL DEFAULT 0,
        summary         TEXT NOT NULL DEFAULT '',
        created_at      REAL NOT NULL,
        updated_at      REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        message_id      TEXT NOT NULL UNIQUE,
        conversation_id TEXT NOT NULL,
        seq             INTEGER NOT NULL,
        role            TEXT NOT NULL,
        content         TEXT NOT NULL DEFAULT '',
        modality        TEXT NOT NULL DEFAULT 'typed',
        state           TEXT NOT NULL DEFAULT 'received',
        request_id      TEXT NOT NULL DEFAULT '',
        reply_to        TEXT NOT NULL DEFAULT '',
        task_ids        TEXT NOT NULL DEFAULT '[]',
        mission_ids     TEXT NOT NULL DEFAULT '[]',
        error           TEXT NOT NULL DEFAULT '',
        created_at      REAL NOT NULL,
        updated_at      REAL NOT NULL,
        UNIQUE (conversation_id, seq)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS work_items (
        work_item_id        TEXT PRIMARY KEY,
        conversation_id     TEXT NOT NULL DEFAULT '',
        title               TEXT NOT NULL,
        description         TEXT NOT NULL DEFAULT '',
        runnable            INTEGER NOT NULL DEFAULT 0,
        state               TEXT NOT NULL DEFAULT 'open',
        due_at              TEXT NOT NULL DEFAULT '',
        timezone            TEXT NOT NULL DEFAULT '',
        priority            INTEGER NOT NULL DEFAULT 0,
        dependencies        TEXT NOT NULL DEFAULT '[]',
        acceptance_criteria TEXT NOT NULL DEFAULT '[]',
        risk                TEXT NOT NULL DEFAULT 'low',
        permissions         TEXT NOT NULL DEFAULT '[]',
        project_path        TEXT NOT NULL DEFAULT '',
        version             INTEGER NOT NULL DEFAULT 1,
        origin_message_id   TEXT NOT NULL DEFAULT '',
        latest_run_id       TEXT NOT NULL DEFAULT '',
        created_at          REAL NOT NULL,
        updated_at          REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tasks (
        task_id             TEXT PRIMARY KEY,
        conversation_id     TEXT NOT NULL DEFAULT '',
        mission_id          TEXT NOT NULL DEFAULT '',
        title               TEXT NOT NULL,
        description         TEXT NOT NULL DEFAULT '',
        state               TEXT NOT NULL DEFAULT 'open',
        due_at              TEXT NOT NULL DEFAULT '',
        timezone            TEXT NOT NULL DEFAULT '',
        priority            INTEGER NOT NULL DEFAULT 0,
        dependencies        TEXT NOT NULL DEFAULT '[]',
        acceptance_criteria TEXT NOT NULL DEFAULT '[]',
        risk                TEXT NOT NULL DEFAULT 'low',
        permissions         TEXT NOT NULL DEFAULT '[]',
        worker_task_id      TEXT NOT NULL DEFAULT '',
        version             INTEGER NOT NULL DEFAULT 1,
        origin_message_id   TEXT NOT NULL DEFAULT '',
        created_at          REAL NOT NULL,
        updated_at          REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_runs (
        run_id              TEXT PRIMARY KEY,
        work_item_id        TEXT NOT NULL DEFAULT '',
        sequence            INTEGER NOT NULL DEFAULT 1,
        conversation_id     TEXT NOT NULL DEFAULT '',
        project_path        TEXT NOT NULL DEFAULT '',
        goal                TEXT NOT NULL,
        state               TEXT NOT NULL DEFAULT 'created',
        plan                TEXT NOT NULL DEFAULT '[]',
        acceptance_criteria TEXT NOT NULL DEFAULT '[]',
        priority            INTEGER NOT NULL DEFAULT 0,
        workspace_id        TEXT NOT NULL DEFAULT '',
        base_revision       TEXT NOT NULL DEFAULT '',
        revision            INTEGER NOT NULL DEFAULT 1,
        attempts            INTEGER NOT NULL DEFAULT 0,
        blocked_reason      TEXT NOT NULL DEFAULT '',
        resume_state        TEXT NOT NULL DEFAULT '',
        result              TEXT NOT NULL DEFAULT '{}',
        metadata            TEXT NOT NULL DEFAULT '{}',
        created_at          REAL NOT NULL,
        updated_at          REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        session_id   TEXT PRIMARY KEY,
        role         TEXT NOT NULL,
        mission_id   TEXT NOT NULL DEFAULT '',
        runtime      TEXT NOT NULL DEFAULT '',
        provider     TEXT NOT NULL DEFAULT '',
        model        TEXT NOT NULL DEFAULT '',
        external_id  TEXT NOT NULL DEFAULT '',
        workspace_id TEXT NOT NULL DEFAULT '',
        state        TEXT NOT NULL DEFAULT 'created',
        last_event   TEXT NOT NULL DEFAULT '',
        error        TEXT NOT NULL DEFAULT '',
        created_at   REAL NOT NULL,
        updated_at   REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS changes (
        change_id            TEXT PRIMARY KEY,
        mission_id           TEXT NOT NULL DEFAULT '',
        task_id              TEXT NOT NULL DEFAULT '',
        workspace_id         TEXT NOT NULL DEFAULT '',
        base_revision        TEXT NOT NULL DEFAULT '',
        status               TEXT NOT NULL DEFAULT 'queued',
        summary              TEXT NOT NULL DEFAULT '',
        revision_attempts    INTEGER NOT NULL DEFAULT 0,
        conflict             TEXT NOT NULL DEFAULT '{}',
        integration_revision TEXT NOT NULL DEFAULT '',
        evidence             TEXT NOT NULL DEFAULT '{}',
        created_at           REAL NOT NULL,
        updated_at           REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_events (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        event_type      TEXT NOT NULL,
        actor           TEXT NOT NULL DEFAULT 'system',
        subject_type    TEXT NOT NULL DEFAULT '',
        subject_id      TEXT NOT NULL DEFAULT '',
        conversation_id TEXT NOT NULL DEFAULT '',
        mission_id      TEXT NOT NULL DEFAULT '',
        task_id         TEXT NOT NULL DEFAULT '',
        message         TEXT NOT NULL DEFAULT '',
        data            TEXT NOT NULL DEFAULT '{}',
        timestamp       REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS queue_items (
        id           TEXT PRIMARY KEY,
        lane         TEXT NOT NULL,
        kind         TEXT NOT NULL,
        priority     INTEGER NOT NULL DEFAULT 0,
        mission_id   TEXT NOT NULL DEFAULT '',
        task_id      TEXT NOT NULL DEFAULT '',
        status       TEXT NOT NULL DEFAULT 'queued',
        attempts     INTEGER NOT NULL DEFAULT 0,
        available_at REAL NOT NULL DEFAULT 0,
        payload      TEXT NOT NULL DEFAULT '{}',
        claimed_by   TEXT NOT NULL DEFAULT '',
        created_at   REAL NOT NULL,
        updated_at   REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS provider_state (
        provider    TEXT NOT NULL,
        model       TEXT NOT NULL,
        status      TEXT NOT NULL DEFAULT 'unknown',
        reason      TEXT NOT NULL DEFAULT '',
        retry_after REAL NOT NULL DEFAULT 0,
        checked_at  REAL NOT NULL,
        PRIMARY KEY (provider, model)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS preferences (
        conversation_id TEXT NOT NULL,
        key             TEXT NOT NULL,
        value           TEXT NOT NULL DEFAULT '',
        updated_at      REAL NOT NULL,
        PRIMARY KEY (conversation_id, key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS operations (
        key         TEXT PRIMARY KEY,
        kind        TEXT NOT NULL,
        subject_id  TEXT NOT NULL,
        created_at  REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS notifications (
        notification_id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL DEFAULT '',
        mission_id      TEXT NOT NULL DEFAULT '',
        work_item_id    TEXT NOT NULL DEFAULT '',
        status          TEXT NOT NULL DEFAULT '',
        title           TEXT NOT NULL DEFAULT '',
        summary         TEXT NOT NULL DEFAULT '',
        body            TEXT NOT NULL DEFAULT '',
        data            TEXT NOT NULL DEFAULT '{}',
        read            INTEGER NOT NULL DEFAULT 0,
        read_at         REAL NOT NULL DEFAULT 0,
        created_at      REAL NOT NULL
    )
    """,
)

_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages (conversation_id, seq)",
    "CREATE INDEX IF NOT EXISTS idx_messages_state ON messages (state)",
    "CREATE INDEX IF NOT EXISTS idx_work_items_conv "
    "ON work_items (conversation_id, state)",
    "CREATE INDEX IF NOT EXISTS idx_work_items_runnable "
    "ON work_items (runnable, state)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_conv ON tasks (conversation_id, state)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_mission ON tasks (mission_id)",
    "CREATE INDEX IF NOT EXISTS idx_runs_state ON agent_runs (state, priority)",
    "CREATE INDEX IF NOT EXISTS idx_runs_work_item "
    "ON agent_runs (work_item_id, sequence)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_mission ON sessions (mission_id, role)",
    "CREATE INDEX IF NOT EXISTS idx_audit_subject ON audit_events "
    "(subject_type, subject_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_queue_ready ON queue_items "
    "(lane, status, priority, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_changes_mission ON changes (mission_id)",
    "CREATE INDEX IF NOT EXISTS idx_notifications_conv ON notifications "
    "(conversation_id, created_at)",
)


def _json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return "{}"


def _loads(value: Any, default: Any) -> Any:
    if value in (None, ""):
        return default
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return default
    if default is None:
        return parsed
    return parsed if isinstance(parsed, type(default)) else default


def _now() -> float:
    return time.time()


class OrchestratorStore:
    """One store per OpenUltron process. Safe to call from several threads."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = str(path or Path.home() / ".openjarvis" / "orchestrator.db")
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = sqlite3.connect(
            self.path, check_same_thread=False, timeout=30.0
        )
        self._conn.row_factory = sqlite3.Row
        self._tx_depth = 0
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._migrate()

    # -- lifecycle ------------------------------------------------------
    def _table_exists(self, name: str) -> bool:
        assert self._conn is not None
        row = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        return row is not None

    def _migrate(self) -> None:
        assert self._conn is not None
        legacy_missions = self._table_exists("missions")
        legacy_tasks = self._table_exists("tasks")
        if legacy_missions and self.path != ":memory:":
            try:
                backup = Path(self.path + ".pre-v3.bak")
                if not backup.exists():
                    shutil.copy2(self.path, backup)
            except OSError:
                pass
        for statement in _SCHEMA:
            self._conn.execute(statement)
        for statement in _INDEXES:
            self._conn.execute(statement)
        notification_columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(notifications)").fetchall()
        }
        if "work_item_id" not in notification_columns:
            self._conn.execute(
                "ALTER TABLE notifications ADD COLUMN work_item_id "
                "TEXT NOT NULL DEFAULT ''"
            )
        columns = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(messages)")
        }
        if "sources" not in columns:
            self._conn.execute(
                "ALTER TABLE messages ADD COLUMN sources TEXT NOT NULL DEFAULT '[]'"
            )
        if legacy_missions:
            self._migrate_legacy_missions()
        if legacy_tasks:
            legacy_rows = self._conn.execute(
                "SELECT * FROM tasks WHERE mission_id = ''"
            ).fetchall()
            for row in legacy_rows:
                self._conn.execute(
                    "INSERT OR IGNORE INTO work_items (work_item_id, "
                    "conversation_id, title, description, runnable, state, "
                    "due_at, timezone, priority, dependencies, "
                    "acceptance_criteria, risk, permissions, project_path, "
                    "version, origin_message_id, latest_run_id, created_at, "
                    "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        row["task_id"],
                        row["conversation_id"],
                        row["title"],
                        row["description"],
                        0,
                        row["state"],
                        row["due_at"],
                        row["timezone"],
                        int(row["priority"]),
                        row["dependencies"],
                        row["acceptance_criteria"],
                        row["risk"],
                        row["permissions"],
                        "",
                        int(row["version"]),
                        row["origin_message_id"],
                        "",
                        float(row["created_at"]),
                        float(row["updated_at"]),
                    ),
                )
        row = self._conn.execute(
            "SELECT MAX(version) AS version FROM schema_migrations"
        ).fetchone()
        applied = int(row["version"] or 0) if row else 0
        if applied < SCHEMA_VERSION:
            self._conn.execute(
                "INSERT OR REPLACE INTO schema_migrations (version, applied_at) "
                "VALUES (?, ?)",
                (SCHEMA_VERSION, _now()),
            )
        self._conn.commit()

    def _migrate_legacy_missions(self) -> None:
        """Copy old mission rows into Work Items + Agent Runs without data loss."""
        assert self._conn is not None
        rows = self._conn.execute(
            "SELECT * FROM missions ORDER BY created_at"
        ).fetchall()
        state_map = {
            "accepted": "done",
            "cancelled": "cancelled",
            "rejected": "cancelled",
            "failed": "blocked",
            "blocked_provider_unavailable": "blocked",
            "blocked_permission": "blocked",
            "blocked_resource": "blocked",
            "needs_clarification": "blocked",
            "paused": "blocked",
            "created": "open",
            "awaiting_user_approval": "open",
        }
        for row in rows:
            mission_id = str(row["mission_id"])
            suffix = (
                mission_id[len("mission-") :]
                if mission_id.startswith("mission-")
                else mission_id
            )
            work_item_id = "work-" + suffix
            metadata = _loads(row["metadata"], {})
            goal = str(row["goal"] or "")
            state = state_map.get(str(row["state"]), "in_progress")
            self._conn.execute(
                "INSERT OR IGNORE INTO work_items (work_item_id, "
                "conversation_id, title, description, runnable, state, "
                "due_at, timezone, priority, dependencies, acceptance_criteria, "
                "risk, permissions, project_path, version, origin_message_id, "
                "latest_run_id, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    work_item_id,
                    row["conversation_id"],
                    goal[:300],
                    goal,
                    1,
                    state,
                    "",
                    "",
                    int(row["priority"]),
                    "[]",
                    row["acceptance_criteria"],
                    str(metadata.get("risk") or "low"),
                    _json(metadata.get("permissions") or []),
                    row["project_path"],
                    1,
                    str(metadata.get("origin_message_id") or ""),
                    mission_id,
                    float(row["created_at"]),
                    float(row["updated_at"]),
                ),
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO agent_runs (run_id, work_item_id, "
                "sequence, conversation_id, project_path, goal, state, plan, "
                "acceptance_criteria, priority, workspace_id, base_revision, "
                "revision, attempts, blocked_reason, resume_state, result, "
                "metadata, created_at, updated_at) "
                "VALUES (?,?,1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    mission_id,
                    work_item_id,
                    row["conversation_id"],
                    row["project_path"],
                    row["goal"],
                    row["state"],
                    row["plan"],
                    row["acceptance_criteria"],
                    int(row["priority"]),
                    row["workspace_id"],
                    row["base_revision"],
                    int(row["revision"]),
                    int(row["attempts"]),
                    row["blocked_reason"],
                    row["resume_state"],
                    row["result"],
                    row["metadata"],
                    float(row["created_at"]),
                    float(row["updated_at"]),
                ),
            )
        self._conn.execute(
            "UPDATE notifications SET work_item_id = COALESCE(("
            "SELECT work_item_id FROM agent_runs "
            "WHERE agent_runs.run_id = notifications.mission_id), '')"
        )
        self._conn.execute("DROP TABLE missions")

    def schema_version(self) -> int:
        with self._lock:
            assert self._conn is not None
            row = self._conn.execute(
                "SELECT MAX(version) AS version FROM schema_migrations"
            ).fetchone()
            return int(row["version"] or 0) if row else 0

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.commit()
                self._conn.close()
                self._conn = None

    @property
    def closed(self) -> bool:
        return self._conn is None

    def _execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        assert self._conn is not None, "orchestrator store is closed"
        return self._conn.execute(sql, tuple(params))

    def _commit(self) -> None:
        assert self._conn is not None
        if self._tx_depth == 0:
            self._conn.commit()

    @contextmanager
    def transaction(self):
        """Group writes into one atomic transaction; roll back on any error.

        Nested calls share the outer transaction. The store lock is held for
        the whole block, so readers on this connection cannot observe partial
        state.
        """
        with self._lock:
            assert self._conn is not None, "orchestrator store is closed"
            outer = self._tx_depth == 0
            if outer:
                self._conn.execute("BEGIN IMMEDIATE")
            self._tx_depth += 1
            try:
                yield self
            except BaseException:
                self._tx_depth -= 1
                if outer:
                    self._conn.rollback()
                raise
            else:
                self._tx_depth -= 1
                if outer:
                    self._conn.commit()

    # -- conversations --------------------------------------------------
    def create_conversation(
        self,
        title: str = "",
        *,
        profile: str = "local",
        project_path: str = "",
        conversation_id: str | None = None,
    ) -> Conversation:
        conversation = Conversation(
            conversation_id=conversation_id or new_id("conv"),
            title=str(title or "")[:200],
            profile=str(profile or "local")[:64],
            project_path=str(project_path or "")[:2048],
            revision=0,
            created_at=_now(),
            updated_at=_now(),
        )
        with self._lock:
            self._execute(
                "INSERT INTO conversations (conversation_id, title, profile, "
                "project_path, status, revision, summary, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    conversation.conversation_id,
                    conversation.title,
                    conversation.profile,
                    conversation.project_path,
                    conversation.status,
                    conversation.revision,
                    conversation.summary,
                    conversation.created_at,
                    conversation.updated_at,
                ),
            )
            self._commit()
        return conversation

    def _conversation_row(self, row: sqlite3.Row) -> Conversation:
        return Conversation(
            conversation_id=row["conversation_id"],
            title=row["title"],
            profile=row["profile"],
            project_path=row["project_path"],
            status=row["status"],
            revision=int(row["revision"]),
            summary=row["summary"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def get_conversation(self, conversation_id: str) -> Conversation | None:
        with self._lock:
            row = self._execute(
                "SELECT * FROM conversations WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
        return self._conversation_row(row) if row else None

    def require_conversation(self, conversation_id: str) -> Conversation:
        conversation = self.get_conversation(conversation_id)
        if conversation is None:
            raise NotFound(f"no conversation {conversation_id}")
        return conversation

    def list_conversations(
        self, *, limit: int = 50, status: str | None = None
    ) -> list[Conversation]:
        limit = max(1, min(int(limit), MAX_PAGE))
        sql = "SELECT * FROM conversations"
        params: list[Any] = []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._execute(sql, params).fetchall()
        return [self._conversation_row(row) for row in rows]

    def update_conversation(
        self,
        conversation_id: str,
        *,
        title: str | None = None,
        summary: str | None = None,
        status: str | None = None,
        project_path: str | None = None,
        expected_revision: int | None = None,
        bump_revision: bool = True,
    ) -> Conversation:
        with self._lock:
            current = self.require_conversation(conversation_id)
            if expected_revision is not None and current.revision != expected_revision:
                raise StaleVersion(
                    f"conversation {conversation_id} is at revision "
                    f"{current.revision}, not {expected_revision}"
                )
            fields = {
                "title": current.title if title is None else str(title)[:200],
                "summary": current.summary if summary is None else str(summary),
                "status": current.status if status is None else str(status),
                "project_path": (
                    current.project_path
                    if project_path is None
                    else str(project_path)[:2048]
                ),
                "revision": current.revision + (1 if bump_revision else 0),
                "updated_at": _now(),
            }
            self._execute(
                "UPDATE conversations SET title=?, summary=?, status=?, "
                "project_path=?, revision=?, updated_at=? "
                "WHERE conversation_id=?",
                (
                    fields["title"],
                    fields["summary"],
                    fields["status"],
                    fields["project_path"],
                    fields["revision"],
                    fields["updated_at"],
                    conversation_id,
                ),
            )
            self._commit()
        return self.require_conversation(conversation_id)

    # -- messages -------------------------------------------------------
    def add_message(
        self,
        conversation_id: str,
        *,
        role: str,
        content: str,
        modality: str = "typed",
        state: str = MessageState.RECEIVED.value,
        request_id: str = "",
        reply_to: str = "",
        sources: Iterable[dict[str, str]] = (),
        task_ids: Iterable[str] = (),
        mission_ids: Iterable[str] = (),
        message_id: str | None = None,
        seq: int | None = None,
    ) -> Message:
        """Append one message. (conversation, seq) is unique, so a retry with
        the same id returns the stored row instead of duplicating it."""
        with self._lock:
            self.require_conversation(conversation_id)
            if message_id:
                existing = self.get_message(message_id)
                if existing is not None:
                    return existing
            if seq is None:
                row = self._execute(
                    "SELECT COALESCE(MAX(seq), 0) AS seq FROM messages "
                    "WHERE conversation_id = ?",
                    (conversation_id,),
                ).fetchone()
                seq = int(row["seq"]) + 1
            message = Message(
                message_id=message_id or new_id("msg"),
                conversation_id=conversation_id,
                seq=seq,
                role=str(role)[:32],
                content=str(content),
                modality=str(modality)[:16],
                state=str(state)[:32],
                request_id=str(request_id or ""),
                reply_to=str(reply_to or ""),
                sources=list(sources),
                task_ids=list(task_ids or []),
                mission_ids=list(mission_ids or []),
                created_at=_now(),
                updated_at=_now(),
            )
            self._execute(
                "INSERT INTO messages (message_id, conversation_id, seq, role, "
                "content, modality, state, request_id, reply_to, task_ids, "
                "mission_ids, error, created_at, updated_at, sources) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    message.message_id,
                    message.conversation_id,
                    message.seq,
                    message.role,
                    message.content,
                    message.modality,
                    message.state,
                    message.request_id,
                    message.reply_to,
                    _json(message.task_ids),
                    _json(message.mission_ids),
                    "",
                    message.created_at,
                    message.updated_at,
                    _json(message.sources),
                ),
            )
            self._commit()
        return message

    def _message_row(self, row: sqlite3.Row) -> Message:
        return Message(
            message_id=row["message_id"],
            conversation_id=row["conversation_id"],
            seq=int(row["seq"]),
            role=row["role"],
            content=row["content"],
            modality=row["modality"],
            state=row["state"],
            request_id=row["request_id"],
            reply_to=row["reply_to"],
            sources=_loads(row["sources"], []),
            task_ids=_loads(row["task_ids"], []),
            mission_ids=_loads(row["mission_ids"], []),
            error=row["error"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def get_message(self, message_id: str) -> Message | None:
        with self._lock:
            row = self._execute(
                "SELECT * FROM messages WHERE message_id = ?", (message_id,)
            ).fetchone()
        return self._message_row(row) if row else None

    def has_pending_turn_before(self, message: Message) -> bool:
        with self._lock:
            return self._execute(
                "SELECT 1 FROM messages WHERE conversation_id=? AND seq<? "
                "AND role='user' AND state NOT IN ('completed','failed') LIMIT 1",
                (message.conversation_id, message.seq),
            ).fetchone() is not None

    def reply_for(self, message: Message) -> Message | None:
        with self._lock:
            row = self._execute(
                "SELECT * FROM messages WHERE conversation_id=? AND reply_to=? "
                "AND role='assistant' ORDER BY seq LIMIT 1",
                (message.conversation_id, message.message_id),
            ).fetchone()
        return self._message_row(row) if row else None

    def previous_assistant_turn(self, message: Message) -> Message | None:
        """Include an earlier user's reply even when it finished after submission."""
        with self._lock:
            row = self._execute(
                "SELECT a.* FROM messages a LEFT JOIN messages u "
                "ON u.message_id=a.reply_to AND u.conversation_id=a.conversation_id "
                "WHERE a.conversation_id=? AND a.role='assistant' "
                "AND coalesce(u.seq,a.seq) < ? ORDER BY a.seq DESC LIMIT 1",
                (message.conversation_id, message.seq),
            ).fetchone()
        return self._message_row(row) if row else None

    def require_message(self, message_id: str) -> Message:
        message = self.get_message(message_id)
        if message is None:
            raise NotFound(f"no message {message_id}")
        return message

    def find_messages_by_request(self, request_id: str) -> list[Message]:
        with self._lock:
            rows = self._execute(
                "SELECT * FROM messages WHERE request_id = ? ORDER BY id",
                (request_id,),
            ).fetchall()
        return [self._message_row(row) for row in rows]

    def list_messages(
        self, conversation_id: str, *, limit: int = 50, before_seq: int | None = None
    ) -> list[Message]:
        limit = max(1, min(int(limit), MAX_PAGE))
        sql = "SELECT * FROM messages WHERE conversation_id = ?"
        params: list[Any] = [conversation_id]
        if before_seq is not None:
            sql += " AND seq < ?"
            params.append(int(before_seq))
        sql += " ORDER BY seq DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._execute(sql, params).fetchall()
        return [self._message_row(row) for row in reversed(rows)]

    def update_message_content(self, message_id: str, content: str) -> Message:
        with self._lock:
            self.require_message(message_id)
            self._execute(
                "UPDATE messages SET content=?, updated_at=? WHERE message_id=?",
                (str(content), _now(), message_id),
            )
            self._commit()
        return self.require_message(message_id)

    def update_message_request(self, message_id: str, request_id: str) -> Message:
        with self._lock:
            self.require_message(message_id)
            self._execute(
                "UPDATE messages SET request_id=?, updated_at=? WHERE message_id=?",
                (str(request_id), _now(), message_id),
            )
            self._commit()
        return self.require_message(message_id)

    def set_message_state(
        self,
        message_id: str,
        state: str | MessageState,
        *,
        error: str | None = None,
        task_ids: Iterable[str] | None = None,
        mission_ids: Iterable[str] | None = None,
    ) -> Message:
        target = MessageState(state) if not isinstance(state, MessageState) else state
        with self._lock:
            message = self.require_message(message_id)
            current = MessageState(message.state)
            if current != target:
                ensure_message_move(current, target)
            sql = "UPDATE messages SET state=?, updated_at=?"
            params: list[Any] = [target.value, _now()]
            if error is not None:
                sql += ", error=?"
                params.append(str(error)[:2000])
            if task_ids is not None:
                sql += ", task_ids=?"
                params.append(_json(list(task_ids)))
            if mission_ids is not None:
                sql += ", mission_ids=?"
                params.append(_json(list(mission_ids)))
            sql += " WHERE message_id=?"
            params.append(message_id)
            self._execute(sql, params)
            self._commit()
        return self.require_message(message_id)

    # -- work items -----------------------------------------------------
    def create_work_item(
        self,
        *,
        title: str,
        description: str = "",
        conversation_id: str = "",
        runnable: bool = False,
        due_at: str = "",
        timezone: str = "",
        priority: int = 0,
        dependencies: Iterable[str] = (),
        acceptance_criteria: Iterable[str] = (),
        risk: str = "low",
        permissions: Iterable[str] = (),
        project_path: str = "",
        origin_message_id: str = "",
        latest_run_id: str = "",
        work_item_id: str | None = None,
    ) -> WorkItem:
        work_item = WorkItem(
            work_item_id=work_item_id or new_id("work"),
            conversation_id=conversation_id,
            title=str(title)[:300],
            description=str(description)[:20000],
            runnable=bool(runnable),
            state=TaskState.OPEN.value,
            due_at=str(due_at or "")[:64],
            timezone=str(timezone or "")[:64],
            priority=max(0, min(int(priority), 100)),
            dependencies=list(dependencies or []),
            acceptance_criteria=[
                str(item)[:1000] for item in acceptance_criteria or []
            ],
            risk=str(risk or "low")[:32],
            permissions=[str(item)[:64] for item in permissions or []],
            project_path=str(project_path or "")[:2048],
            version=1,
            origin_message_id=origin_message_id,
            latest_run_id=latest_run_id,
            created_at=_now(),
            updated_at=_now(),
        )
        with self._lock:
            self._execute(
                "INSERT INTO work_items (work_item_id, conversation_id, title, "
                "description, runnable, state, due_at, timezone, priority, "
                "dependencies, acceptance_criteria, risk, permissions, "
                "project_path, version, origin_message_id, latest_run_id, "
                "created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    work_item.work_item_id,
                    work_item.conversation_id,
                    work_item.title,
                    work_item.description,
                    1 if work_item.runnable else 0,
                    work_item.state,
                    work_item.due_at,
                    work_item.timezone,
                    work_item.priority,
                    _json(work_item.dependencies),
                    _json(work_item.acceptance_criteria),
                    work_item.risk,
                    _json(work_item.permissions),
                    work_item.project_path,
                    work_item.version,
                    work_item.origin_message_id,
                    work_item.latest_run_id,
                    work_item.created_at,
                    work_item.updated_at,
                ),
            )
            self._commit()
        return work_item

    def _work_item_row(self, row: sqlite3.Row) -> WorkItem:
        return WorkItem(
            work_item_id=row["work_item_id"],
            conversation_id=row["conversation_id"],
            title=row["title"],
            description=row["description"],
            runnable=bool(row["runnable"]),
            state=row["state"],
            due_at=row["due_at"],
            timezone=row["timezone"],
            priority=int(row["priority"]),
            dependencies=_loads(row["dependencies"], []),
            acceptance_criteria=_loads(row["acceptance_criteria"], []),
            risk=row["risk"],
            permissions=_loads(row["permissions"], []),
            project_path=row["project_path"],
            version=int(row["version"]),
            origin_message_id=row["origin_message_id"],
            latest_run_id=row["latest_run_id"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def get_work_item(self, work_item_id: str) -> WorkItem | None:
        with self._lock:
            row = self._execute(
                "SELECT * FROM work_items WHERE work_item_id = ?", (work_item_id,)
            ).fetchone()
        return self._work_item_row(row) if row else None

    def require_work_item(self, work_item_id: str) -> WorkItem:
        work_item = self.get_work_item(work_item_id)
        if work_item is None:
            raise NotFound(f"no work item {work_item_id}")
        return work_item

    def list_work_items(
        self,
        *,
        conversation_id: str | None = None,
        runnable: bool | None = None,
        state: str | None = None,
        states: Iterable[str] | None = None,
        limit: int = 100,
    ) -> list[WorkItem]:
        limit = max(1, min(int(limit), MAX_PAGE))
        clauses: list[str] = []
        params: list[Any] = []
        if conversation_id:
            clauses.append("conversation_id = ?")
            params.append(conversation_id)
        if runnable is not None:
            clauses.append("runnable = ?")
            params.append(1 if runnable else 0)
        if state:
            clauses.append("state = ?")
            params.append(state)
        if states:
            values = [str(item) for item in states]
            clauses.append(f"state IN ({','.join('?' for _ in values)})")
            params.extend(values)
        sql = "SELECT * FROM work_items"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY priority DESC, created_at ASC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._execute(sql, params).fetchall()
        return [self._work_item_row(row) for row in rows]

    def iter_conversation_work_items(
        self, conversation_id: str, states: Sequence[str] = ()
    ) -> Iterator[WorkItem]:
        """Stream the whole selection for date filtering and an exact total."""
        sql = "SELECT * FROM work_items WHERE conversation_id=?"
        if states:
            sql += " AND state IN (" + ",".join("?" for _ in states) + ")"
        sql += " ORDER BY priority DESC, created_at, rowid"
        with self._lock:
            cursor = self._execute(sql, (conversation_id, *states))
            try:
                for row in cursor:
                    yield self._work_item_row(row)
            finally:
                cursor.close()

    _WORK_ITEM_UPDATABLE = frozenset(
        {
            "title",
            "description",
            "runnable",
            "state",
            "due_at",
            "timezone",
            "priority",
            "dependencies",
            "acceptance_criteria",
            "risk",
            "permissions",
            "project_path",
            "latest_run_id",
        }
    )

    def update_work_item(
        self,
        work_item_id: str,
        changes: Mapping[str, Any],
        *,
        expected_version: int | None = None,
    ) -> WorkItem:
        unknown = set(changes) - self._WORK_ITEM_UPDATABLE
        if unknown:
            raise InvalidState(
                f"work item fields cannot be changed: {sorted(unknown)}"
            )
        with self._lock:
            current = self.require_work_item(work_item_id)
            if expected_version is not None and current.version != expected_version:
                raise StaleVersion(
                    f"work item {work_item_id} is at version {current.version}, "
                    f"not {expected_version}"
                )
            values: dict[str, Any] = {}
            for name, value in changes.items():
                if name == "state":
                    ensure_task_move(TaskState(current.state), TaskState(value))
                    values[name] = TaskState(value).value
                elif name == "runnable":
                    values[name] = 1 if value else 0
                elif name == "priority":
                    values[name] = max(0, min(int(value), 100))
                elif name in {"dependencies", "acceptance_criteria", "permissions"}:
                    values[name] = _json(list(value or []))
                elif name in {"due_at", "timezone", "title", "description"}:
                    limit = 300 if name == "title" else 20000
                    values[name] = str(value or "")[:limit]
                else:
                    values[name] = value
            values["version"] = current.version + 1
            values["updated_at"] = _now()
            assignments = ", ".join(f"{name}=?" for name in values)
            self._execute(
                f"UPDATE work_items SET {assignments} WHERE work_item_id=?",
                [*values.values(), work_item_id],
            )
            self._commit()
        return self.require_work_item(work_item_id)

    def set_work_item_state(
        self,
        work_item_id: str,
        state: str | TaskState,
        *,
        expected_version: int | None = None,
    ) -> WorkItem:
        target = TaskState(state) if not isinstance(state, TaskState) else state
        return self.update_work_item(
            work_item_id, {"state": target.value}, expected_version=expected_version
        )

    def _sync_work_item_state(
        self, work_item_id: str, run_state: str, *, run_id: str = ""
    ) -> None:
        if not work_item_id:
            return
        try:
            current = self.get_work_item(work_item_id)
        except Exception:  # noqa: BLE001 - sync must not hide the run transition
            return
        if current is None or current.state == TaskState.CANCELLED.value:
            # Cancelling a Work Item explicitly keeps it cancelled; a cancelled
            # or rejected run alone leaves the item retryable.
            return
        mapped = {
            MissionState.ACCEPTED.value: TaskState.DONE.value,
            MissionState.CANCELLED.value: TaskState.OPEN.value,
            MissionState.REJECTED.value: TaskState.OPEN.value,
            MissionState.FAILED.value: TaskState.BLOCKED.value,
            MissionState.PAUSED.value: TaskState.BLOCKED.value,
            MissionState.BLOCKED_PROVIDER_UNAVAILABLE.value: TaskState.BLOCKED.value,
            MissionState.BLOCKED_PERMISSION.value: TaskState.BLOCKED.value,
            MissionState.BLOCKED_RESOURCE.value: TaskState.BLOCKED.value,
            MissionState.NEEDS_CLARIFICATION.value: TaskState.BLOCKED.value,
            MissionState.CREATED.value: TaskState.OPEN.value,
            MissionState.AWAITING_USER_APPROVAL.value: TaskState.OPEN.value,
        }.get(run_state, TaskState.IN_PROGRESS.value)
        if current.state == mapped and (not run_id or current.latest_run_id == run_id):
            return
        with self._lock:
            fields: dict[str, Any] = {
                "state": mapped,
                "version": current.version + 1,
                "updated_at": _now(),
            }
            if run_id:
                fields["latest_run_id"] = run_id
            assignments = ", ".join(f"{name}=?" for name in fields)
            self._execute(
                f"UPDATE work_items SET {assignments} WHERE work_item_id=?",
                [*fields.values(), work_item_id],
            )
            self._commit()

    def list_runs(
        self,
        *,
        work_item_id: str | None = None,
        conversation_id: str | None = None,
        state: str | None = None,
        states: Iterable[str] | None = None,
        limit: int = 100,
    ) -> list[Mission]:
        clauses: list[str] = []
        params: list[Any] = []
        for name, value in (
            ("work_item_id", work_item_id),
            ("conversation_id", conversation_id),
            ("state", state),
        ):
            if value:
                clauses.append(f"{name} = ?")
                params.append(value)
        if states:
            values = [str(item) for item in states]
            clauses.append(f"state IN ({','.join('?' for _ in values)})")
            params.extend(values)
        sql = "SELECT * FROM agent_runs"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at ASC LIMIT ?"
        params.append(max(1, min(int(limit), MAX_PAGE)))
        with self._lock:
            rows = self._execute(sql, params).fetchall()
        return [self._mission_row(row) for row in rows]

    # -- tasks ----------------------------------------------------------
    def create_task(
        self,
        *,
        title: str,
        description: str = "",
        conversation_id: str = "",
        mission_id: str = "",
        due_at: str = "",
        timezone: str = "",
        priority: int = 0,
        dependencies: Iterable[str] = (),
        acceptance_criteria: Iterable[str] = (),
        risk: str = "low",
        permissions: Iterable[str] = (),
        origin_message_id: str = "",
        task_id: str | None = None,
    ) -> Task:
        task = Task(
            task_id=task_id or new_id("task"),
            conversation_id=conversation_id,
            mission_id=mission_id,
            title=str(title)[:300],
            description=str(description)[:20000],
            due_at=str(due_at or "")[:64],
            timezone=str(timezone or "")[:64],
            priority=max(0, min(int(priority), 100)),
            dependencies=list(dependencies or []),
            acceptance_criteria=[
                str(item)[:1000] for item in acceptance_criteria or []
            ],
            risk=str(risk or "low")[:32],
            permissions=[str(item)[:64] for item in permissions or []],
            origin_message_id=origin_message_id,
            created_at=_now(),
            updated_at=_now(),
        )
        with self._lock:
            self._execute(
                "INSERT INTO tasks (task_id, conversation_id, mission_id, title, "
                "description, state, due_at, timezone, priority, dependencies, "
                "acceptance_criteria, risk, permissions, worker_task_id, version, "
                "origin_message_id, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    task.task_id,
                    task.conversation_id,
                    task.mission_id,
                    task.title,
                    task.description,
                    task.state,
                    task.due_at,
                    task.timezone,
                    task.priority,
                    _json(task.dependencies),
                    _json(task.acceptance_criteria),
                    task.risk,
                    _json(task.permissions),
                    "",
                    task.version,
                    task.origin_message_id,
                    task.created_at,
                    task.updated_at,
                ),
            )
            self._commit()
        return task

    def _task_row(self, row: sqlite3.Row) -> Task:
        return Task(
            task_id=row["task_id"],
            conversation_id=row["conversation_id"],
            mission_id=row["mission_id"],
            title=row["title"],
            description=row["description"],
            state=row["state"],
            due_at=row["due_at"],
            timezone=row["timezone"],
            priority=int(row["priority"]),
            dependencies=_loads(row["dependencies"], []),
            acceptance_criteria=_loads(row["acceptance_criteria"], []),
            risk=row["risk"],
            permissions=_loads(row["permissions"], []),
            worker_task_id=row["worker_task_id"],
            version=int(row["version"]),
            origin_message_id=row["origin_message_id"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def get_task(self, task_id: str) -> Task | None:
        with self._lock:
            row = self._execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        return self._task_row(row) if row else None

    def require_task(self, task_id: str) -> Task:
        task = self.get_task(task_id)
        if task is None:
            raise NotFound(f"no task {task_id}")
        return task

    def list_tasks(
        self,
        *,
        conversation_id: str | None = None,
        mission_id: str | None = None,
        state: str | None = None,
        states: Iterable[str] | None = None,
        limit: int = 100,
    ) -> list[Task]:
        limit = max(1, min(int(limit), MAX_PAGE))
        clauses: list[str] = []
        params: list[Any] = []
        if conversation_id:
            clauses.append("conversation_id = ?")
            params.append(conversation_id)
        if mission_id:
            clauses.append("mission_id = ?")
            params.append(mission_id)
        if state:
            clauses.append("state = ?")
            params.append(state)
        if states:
            values = [str(item) for item in states]
            clauses.append(f"state IN ({','.join('?' for _ in values)})")
            params.extend(values)
        sql = "SELECT * FROM tasks"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY priority DESC, created_at ASC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._execute(sql, params).fetchall()
        return [self._task_row(row) for row in rows]

    _TASK_UPDATABLE = frozenset(
        {
            "title",
            "description",
            "state",
            "due_at",
            "timezone",
            "priority",
            "dependencies",
            "acceptance_criteria",
            "risk",
            "permissions",
            "worker_task_id",
            "mission_id",
        }
    )

    def update_task(
        self,
        task_id: str,
        changes: Mapping[str, Any],
        *,
        expected_version: int | None = None,
    ) -> Task:
        unknown = set(changes) - self._TASK_UPDATABLE
        if unknown:
            raise InvalidState(f"task fields cannot be changed: {sorted(unknown)}")
        with self._lock:
            current = self.require_task(task_id)
            if expected_version is not None and current.version != expected_version:
                raise StaleVersion(
                    f"task {task_id} is at version {current.version}, "
                    f"not {expected_version}"
                )
            values: dict[str, Any] = {}
            for name, value in changes.items():
                if name == "state":
                    ensure_task_move(TaskState(current.state), TaskState(value))
                    values[name] = TaskState(value).value
                elif name == "priority":
                    values[name] = max(0, min(int(value), 100))
                elif name in {"dependencies", "acceptance_criteria", "permissions"}:
                    values[name] = _json(list(value or []))
                elif name in {"due_at", "timezone"}:
                    values[name] = str(value or "")[:64]
                else:
                    values[name] = value
            values["version"] = current.version + 1
            values["updated_at"] = _now()
            assignments = ", ".join(f"{name}=?" for name in values)
            self._execute(
                f"UPDATE tasks SET {assignments} WHERE task_id=?",
                [*values.values(), task_id],
            )
            self._commit()
        return self.require_task(task_id)

    def set_task_state(
        self,
        task_id: str,
        state: str | TaskState,
        *,
        expected_version: int | None = None,
    ) -> Task:
        target = TaskState(state) if not isinstance(state, TaskState) else state
        return self.update_task(
            task_id, {"state": target.value}, expected_version=expected_version
        )

    # -- agent runs (historical mission API names stay compatible) ------
    def create_mission(
        self,
        *,
        goal: str,
        conversation_id: str = "",
        project_path: str = "",
        plan: Iterable[Mapping[str, Any]] = (),
        acceptance_criteria: Iterable[str] = (),
        priority: int = 0,
        metadata: Mapping[str, Any] | None = None,
        mission_id: str | None = None,
        work_item_id: str = "",
        sequence: int | None = None,
    ) -> Mission:
        meta = dict(metadata or {})
        if work_item_id:
            work_item = self.require_work_item(work_item_id)
        else:
            goal_text = str(goal).strip()
            first_line = goal_text.splitlines()[0] if goal_text else "Work item"
            work_item = self.create_work_item(
                title=first_line[:300],
                description=str(goal),
                conversation_id=conversation_id,
                runnable=True,
                acceptance_criteria=acceptance_criteria,
                priority=priority,
                risk=str(meta.get("risk") or "low"),
                permissions=list(meta.get("permissions") or []),
                project_path=str(project_path or ""),
                origin_message_id=str(meta.get("origin_message_id") or ""),
            )
        with self._lock:
            if sequence is None:
                row = self._execute(
                    "SELECT COALESCE(MAX(sequence), 0) AS n FROM agent_runs "
                    "WHERE work_item_id = ?",
                    (work_item.work_item_id,),
                ).fetchone()
                sequence = int(row["n"] or 0) + 1
            mission = Mission(
                mission_id=mission_id or new_id("run"),
                work_item_id=work_item.work_item_id,
                sequence=int(sequence),
                conversation_id=conversation_id,
                project_path=str(project_path or work_item.project_path or "")[:2048],
                goal=str(goal)[:20000],
                plan=[dict(step) for step in plan or []],
                acceptance_criteria=[
                    str(item)[:1000] for item in acceptance_criteria or []
                ]
                or list(work_item.acceptance_criteria),
                priority=max(0, min(int(priority or work_item.priority), 100)),
                metadata=meta,
                created_at=_now(),
                updated_at=_now(),
            )
            self._execute(
                "INSERT INTO agent_runs (run_id, work_item_id, sequence, "
                "conversation_id, project_path, goal, state, plan, "
                "acceptance_criteria, priority, workspace_id, base_revision, "
                "revision, attempts, blocked_reason, resume_state, result, "
                "metadata, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    mission.mission_id,
                    mission.work_item_id,
                    mission.sequence,
                    mission.conversation_id,
                    mission.project_path,
                    mission.goal,
                    mission.state,
                    _json(mission.plan),
                    _json(mission.acceptance_criteria),
                    mission.priority,
                    "",
                    "",
                    mission.revision,
                    0,
                    "",
                    "",
                    "{}",
                    _json(mission.metadata),
                    mission.created_at,
                    mission.updated_at,
                ),
            )
            self._execute(
                "UPDATE work_items SET latest_run_id=?, updated_at=? "
                "WHERE work_item_id=?",
                (mission.mission_id, mission.updated_at, mission.work_item_id),
            )
            self._commit()
        return mission

    def _mission_row(self, row: sqlite3.Row) -> Mission:
        return Mission(
            mission_id=row["run_id"],
            work_item_id=row["work_item_id"],
            sequence=int(row["sequence"]),
            conversation_id=row["conversation_id"],
            project_path=row["project_path"],
            goal=row["goal"],
            state=row["state"],
            plan=_loads(row["plan"], []),
            acceptance_criteria=_loads(row["acceptance_criteria"], []),
            priority=int(row["priority"]),
            workspace_id=row["workspace_id"],
            base_revision=row["base_revision"],
            revision=int(row["revision"]),
            attempts=int(row["attempts"]),
            blocked_reason=row["blocked_reason"],
            resume_state=row["resume_state"],
            result=_loads(row["result"], {}),
            metadata=_loads(row["metadata"], {}),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def get_mission(self, mission_id: str) -> Mission | None:
        with self._lock:
            row = self._execute(
                "SELECT * FROM agent_runs WHERE run_id = ?", (mission_id,)
            ).fetchone()
        return self._mission_row(row) if row else None

    def require_mission(self, mission_id: str) -> Mission:
        mission = self.get_mission(mission_id)
        if mission is None:
            raise NotFound(f"no agent run {mission_id}")
        return mission

    def list_missions(
        self,
        *,
        state: str | None = None,
        states: Iterable[str] | None = None,
        conversation_id: str | None = None,
        work_item_id: str | None = None,
        limit: int = 100,
    ) -> list[Mission]:
        limit = max(1, min(int(limit), MAX_PAGE))
        clauses: list[str] = []
        params: list[Any] = []
        if state:
            clauses.append("state = ?")
            params.append(state)
        if states:
            values = [str(item) for item in states]
            clauses.append(f"state IN ({','.join('?' for _ in values)})")
            params.extend(values)
        if conversation_id:
            clauses.append("conversation_id = ?")
            params.append(conversation_id)
        if work_item_id:
            clauses.append("work_item_id = ?")
            params.append(work_item_id)
        sql = "SELECT * FROM agent_runs"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY priority DESC, created_at ASC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._execute(sql, params).fetchall()
        return [self._mission_row(row) for row in rows]

    _MISSION_UPDATABLE = frozenset(
        {
            "goal",
            "plan",
            "acceptance_criteria",
            "priority",
            "workspace_id",
            "base_revision",
            "blocked_reason",
            "resume_state",
            "result",
            "metadata",
            "attempts",
            "project_path",
        }
    )

    def transition_mission(
        self,
        mission_id: str,
        target: str | MissionState,
        *,
        reason: str = "",
        expected_state: str | MissionState | None = None,
        **fields: Any,
    ) -> Mission:
        """Move an agent run forward. Illegal moves raise and change nothing."""
        goal = MissionState(target) if not isinstance(target, MissionState) else target
        with self._lock:
            mission = self.require_mission(mission_id)
            current = MissionState(mission.state)
            if expected_state is not None:
                expected = (
                    MissionState(expected_state)
                    if not isinstance(expected_state, MissionState)
                    else expected_state
                )
                if current != expected:
                    raise StaleVersion(
                        f"agent run {mission_id} is {current.value}, "
                        f"not {expected.value}"
                    )
            if current != goal:
                ensure_mission_move(current, goal)
            resume = mission.resume_state
            if goal in {
                MissionState.BLOCKED_PROVIDER_UNAVAILABLE,
                MissionState.BLOCKED_PERMISSION,
                MissionState.BLOCKED_RESOURCE,
                MissionState.PAUSED,
                MissionState.NEEDS_CLARIFICATION,
            }:
                resume = current.value
            elif current in {
                MissionState.PAUSED,
                MissionState.BLOCKED_PROVIDER_UNAVAILABLE,
                MissionState.BLOCKED_PERMISSION,
                MissionState.BLOCKED_RESOURCE,
                MissionState.NEEDS_CLARIFICATION,
            }:
                resume = ""
            unknown = set(fields) - self._MISSION_UPDATABLE
            if unknown:
                raise InvalidState(
                    f"agent run fields cannot be changed: {sorted(unknown)}"
                )
            values: dict[str, Any] = {"state": goal.value, "resume_state": resume}
            for name, value in fields.items():
                if name in {"plan", "acceptance_criteria", "metadata", "result"}:
                    values[name] = _json(value)
                elif name == "priority":
                    values[name] = max(0, min(int(value), 100))
                elif name == "attempts":
                    values[name] = int(value)
                else:
                    values[name] = str(value)[:2048]
            values["revision"] = mission.revision + 1
            values["updated_at"] = _now()
            if reason and "blocked_reason" not in values:
                values["blocked_reason"] = str(reason)[:2000]
            elif goal is MissionState.RUNNING or goal is MissionState.READY:
                values.setdefault("blocked_reason", "")
            assignments = ", ".join(f"{name}=?" for name in values)
            self._execute(
                f"UPDATE agent_runs SET {assignments} WHERE run_id=?",
                [*values.values(), mission_id],
            )
            self._commit()
            self._sync_work_item_state(
                mission.work_item_id, goal.value, run_id=mission_id
            )
        return self.require_mission(mission_id)

    def update_mission_fields(
        self, mission_id: str, changes: Mapping[str, Any]
    ) -> Mission:
        unknown = set(changes) - self._MISSION_UPDATABLE
        if unknown:
            raise InvalidState(f"agent run fields cannot be changed: {sorted(unknown)}")
        with self._lock:
            mission = self.require_mission(mission_id)
            values: dict[str, Any] = {}
            for name, value in changes.items():
                if name in {"plan", "acceptance_criteria", "metadata", "result"}:
                    values[name] = _json(value)
                elif name in {"priority", "attempts"}:
                    values[name] = int(value)
                else:
                    values[name] = str(value)[:2048]
            values["revision"] = mission.revision + 1
            values["updated_at"] = _now()
            assignments = ", ".join(f"{name}=?" for name in values)
            self._execute(
                f"UPDATE agent_runs SET {assignments} WHERE run_id=?",
                [*values.values(), mission_id],
            )
            self._commit()
            if "goal" in changes and mission.work_item_id:
                self._execute(
                    "UPDATE work_items SET title=?, description=?, updated_at=? "
                    "WHERE work_item_id=?",
                    (
                        str(changes["goal"])[:300],
                        str(changes["goal"])[:20000],
                        _now(),
                        mission.work_item_id,
                    ),
                )
                self._commit()
        return self.require_mission(mission_id)

    # -- sessions -------------------------------------------------------
    def create_session(
        self,
        *,
        role: str,
        mission_id: str = "",
        runtime: str = "",
        provider: str = "",
        model: str = "",
        workspace_id: str = "",
        external_id: str = "",
        session_id: str | None = None,
    ) -> AgentSession:
        session = AgentSession(
            session_id=session_id or new_id("sess"),
            role=role,
            mission_id=mission_id,
            runtime=runtime,
            provider=provider,
            model=model,
            workspace_id=workspace_id,
            external_id=external_id,
            state=SessionState.CREATED.value,
            created_at=_now(),
            updated_at=_now(),
        )
        with self._lock:
            self._execute(
                "INSERT INTO sessions (session_id, role, mission_id, runtime, "
                "provider, model, external_id, workspace_id, state, last_event, "
                "error, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    session.session_id,
                    session.role,
                    session.mission_id,
                    session.runtime,
                    session.provider,
                    session.model,
                    session.external_id,
                    session.workspace_id,
                    session.state,
                    "",
                    "",
                    session.created_at,
                    session.updated_at,
                ),
            )
            self._commit()
        return session

    def _session_row(self, row: sqlite3.Row) -> AgentSession:
        return AgentSession(
            session_id=row["session_id"],
            role=row["role"],
            mission_id=row["mission_id"],
            runtime=row["runtime"],
            provider=row["provider"],
            model=row["model"],
            external_id=row["external_id"],
            workspace_id=row["workspace_id"],
            state=row["state"],
            last_event=row["last_event"],
            error=row["error"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def get_session(self, session_id: str) -> AgentSession | None:
        with self._lock:
            row = self._execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        return self._session_row(row) if row else None

    def update_session(
        self,
        session_id: str,
        *,
        state: str | SessionState | None = None,
        external_id: str | None = None,
        model: str | None = None,
        last_event: str | None = None,
        error: str | None = None,
    ) -> AgentSession:
        with self._lock:
            session = self.get_session(session_id)
            if session is None:
                raise NotFound(f"no session {session_id}")
            values: dict[str, Any] = {"updated_at": _now()}
            if state is not None:
                target = (
                    SessionState(state)
                    if not isinstance(state, SessionState)
                    else state
                )
                if target is not SessionState(session.state):
                    allowed = {
                        SessionState.CREATED.value: {
                            SessionState.ACTIVE,
                            SessionState.FAILED,
                            SessionState.CANCELLED,
                            SessionState.LOST,
                        },
                        SessionState.ACTIVE.value: {
                            SessionState.COMPLETED,
                            SessionState.FAILED,
                            SessionState.CANCELLED,
                            SessionState.LOST,
                        },
                        SessionState.LOST.value: {
                            SessionState.ACTIVE,
                            SessionState.COMPLETED,
                            SessionState.FAILED,
                        },
                    }.get(session.state, set())
                    if target not in allowed and target is not SessionState(
                        session.state
                    ):
                        raise InvalidState(
                            f"session cannot move from {session.state} to "
                            f"{target.value}"
                        )
                values["state"] = target.value
            if external_id is not None:
                values["external_id"] = str(external_id)[:200]
            if model is not None:
                values["model"] = str(model)[:200]
            if last_event is not None:
                values["last_event"] = str(last_event)[:2000]
            if error is not None:
                values["error"] = str(error)[:2000]
            assignments = ", ".join(f"{name}=?" for name in values)
            self._execute(
                f"UPDATE sessions SET {assignments} WHERE session_id=?",
                [*values.values(), session_id],
            )
            self._commit()
        return self.get_session(session_id)  # type: ignore[return-value]

    def list_sessions(
        self, *, mission_id: str | None = None, limit: int = 100
    ) -> list[AgentSession]:
        limit = max(1, min(int(limit), MAX_PAGE))
        sql = "SELECT * FROM sessions"
        params: list[Any] = []
        if mission_id:
            sql += " WHERE mission_id = ?"
            params.append(mission_id)
        sql += " ORDER BY created_at ASC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._execute(sql, params).fetchall()
        return [self._session_row(row) for row in rows]

    # -- change mirror --------------------------------------------------
    def record_change(
        self,
        *,
        change_id: str,
        mission_id: str = "",
        task_id: str = "",
        workspace_id: str = "",
        base_revision: str = "",
        status: str = "queued",
        summary: str = "",
    ) -> ProjectChange:
        now = _now()
        with self._lock:
            self._execute(
                "INSERT OR REPLACE INTO changes (change_id, mission_id, task_id, "
                "workspace_id, base_revision, status, summary, revision_attempts, "
                "conflict, integration_revision, evidence, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    change_id,
                    mission_id,
                    task_id,
                    workspace_id,
                    base_revision,
                    status,
                    str(summary)[:2000],
                    0,
                    "{}",
                    "",
                    "{}",
                    now,
                    now,
                ),
            )
            self._commit()
        return self.get_change(change_id)  # type: ignore[return-value]

    def _change_row(self, row: sqlite3.Row) -> ProjectChange:
        return ProjectChange(
            change_id=row["change_id"],
            mission_id=row["mission_id"],
            task_id=row["task_id"],
            workspace_id=row["workspace_id"],
            base_revision=row["base_revision"],
            status=row["status"],
            summary=row["summary"],
            revision_attempts=int(row["revision_attempts"]),
            conflict=_loads(row["conflict"], {}),
            integration_revision=row["integration_revision"],
            evidence=_loads(row["evidence"], {}),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def get_change(self, change_id: str) -> ProjectChange | None:
        with self._lock:
            row = self._execute(
                "SELECT * FROM changes WHERE change_id = ?", (change_id,)
            ).fetchone()
        return self._change_row(row) if row else None

    def update_change(
        self,
        change_id: str,
        *,
        status: str | None = None,
        conflict: Mapping[str, Any] | None = None,
        integration_revision: str | None = None,
        evidence: Mapping[str, Any] | None = None,
        revision_attempts: int | None = None,
    ) -> ProjectChange:
        with self._lock:
            change = self.get_change(change_id)
            if change is None:
                raise NotFound(f"no change {change_id}")
            values: dict[str, Any] = {"updated_at": _now()}
            if status is not None:
                values["status"] = str(status)
            if conflict is not None:
                values["conflict"] = _json(conflict)
            if integration_revision is not None:
                values["integration_revision"] = str(integration_revision)
            if evidence is not None:
                values["evidence"] = _json(evidence)
            if revision_attempts is not None:
                values["revision_attempts"] = int(revision_attempts)
            assignments = ", ".join(f"{name}=?" for name in values)
            self._execute(
                f"UPDATE changes SET {assignments} WHERE change_id=?",
                [*values.values(), change_id],
            )
            self._commit()
        return self.get_change(change_id)  # type: ignore[return-value]

    def list_changes(
        self, *, mission_id: str | None = None, limit: int = 50
    ) -> list[ProjectChange]:
        limit = max(1, min(int(limit), MAX_PAGE))
        sql = "SELECT * FROM changes"
        params: list[Any] = []
        if mission_id:
            sql += " WHERE mission_id = ?"
            params.append(mission_id)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._execute(sql, params).fetchall()
        return [self._change_row(row) for row in rows]

    # -- audit ----------------------------------------------------------
    def record_checkpoint(
        self, mission_id: str, stage: str, data: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """Persist a named boundary in a mission's life.

        Checkpoints are durable on purpose: after a crash the last one shows
        what was already done, and nothing before it is repeated blindly.
        """
        mission = self.get_mission(mission_id)
        if mission is None:
            raise NotFound(f"no mission {mission_id}")
        history = list(mission.metadata.get("checkpoints") or [])
        entry = {
            "stage": str(stage),
            "state": mission.state,
            "at": time.time(),
            "data": dict(data or {}),
        }
        history.append(entry)
        self.update_mission_fields(
            mission_id,
            {"metadata": {**mission.metadata, "checkpoints": history[-100:]}},
        )
        self.append_audit(
            "checkpoint",
            actor="openultron",
            subject_type="mission",
            subject_id=mission_id,
            mission_id=mission_id,
            message=entry["stage"],
            data=entry,
        )
        return entry

    def append_audit(
        self,
        event_type: str,
        *,
        actor: str = "system",
        subject_type: str = "",
        subject_id: str = "",
        conversation_id: str = "",
        mission_id: str = "",
        task_id: str = "",
        message: str = "",
        data: Mapping[str, Any] | None = None,
    ) -> int:
        with self._lock:
            cursor = self._execute(
                "INSERT INTO audit_events (event_type, actor, subject_type, "
                "subject_id, conversation_id, mission_id, task_id, message, data, "
                "timestamp) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    str(event_type)[:120],
                    str(actor)[:120],
                    str(subject_type)[:64],
                    str(subject_id)[:200],
                    str(conversation_id)[:200],
                    str(mission_id)[:200],
                    str(task_id)[:200],
                    str(message)[:2000],
                    _json(dict(data or {})),
                    _now(),
                ),
            )
            self._commit()
            return int(cursor.lastrowid or 0)

    def list_audit(
        self,
        *,
        subject_type: str | None = None,
        subject_id: str | None = None,
        mission_id: str | None = None,
        conversation_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), MAX_PAGE))
        clauses: list[str] = []
        params: list[Any] = []
        for name, value in (
            ("subject_type", subject_type),
            ("subject_id", subject_id),
            ("mission_id", mission_id),
            ("conversation_id", conversation_id),
        ):
            if value:
                clauses.append(f"{name} = ?")
                params.append(value)
        sql = "SELECT * FROM audit_events"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._execute(sql, params).fetchall()
        return [
            {
                "id": int(row["id"]),
                "event_type": row["event_type"],
                "actor": row["actor"],
                "subject_type": row["subject_type"],
                "subject_id": row["subject_id"],
                "conversation_id": row["conversation_id"],
                "mission_id": row["mission_id"],
                "task_id": row["task_id"],
                "message": row["message"],
                "data": _loads(row["data"], {}),
                "timestamp": float(row["timestamp"]),
            }
            for row in reversed(rows)
        ]

    # -- queue ----------------------------------------------------------
    def work_queue(
        self, limit: int = 20, pages: Mapping[str, int] | None = None
    ) -> dict[str, Any]:
        with self._lock:
            assert self._conn is not None, "orchestrator store is closed"
            limit = max(1, min(limit, MAX_PAGE))
            return read_work_queue(self._conn, limit, pages or {})

    def enqueue(
        self,
        *,
        lane: str,
        kind: str,
        priority: int = 0,
        mission_id: str = "",
        task_id: str = "",
        payload: Mapping[str, Any] | None = None,
        available_at: float = 0.0,
        dedupe_key: str = "",
    ) -> QueueItem:
        """Add one unit of work. ``dedupe_key`` stops duplicate live jobs."""
        with self._lock:
            if dedupe_key:
                row = self._execute(
                    "SELECT * FROM queue_items WHERE id = ?", (dedupe_key,)
                ).fetchone()
                if row is not None and row["status"] in {"queued", "running"}:
                    return self._queue_row(row)
            item_id = dedupe_key or new_id("job")
            self._execute(
                "INSERT OR REPLACE INTO queue_items (id, lane, kind, priority, "
                "mission_id, task_id, status, attempts, available_at, payload, "
                "claimed_by, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    item_id,
                    str(lane),
                    str(kind),
                    int(priority),
                    mission_id,
                    task_id,
                    "queued",
                    0,
                    float(available_at or 0.0),
                    _json(dict(payload or {})),
                    "",
                    _now(),
                    _now(),
                ),
            )
            self._commit()
            row = self._execute(
                "SELECT * FROM queue_items WHERE id = ?", (item_id,)
            ).fetchone()
        return self._queue_row(row)

    def _queue_row(self, row: sqlite3.Row) -> QueueItem:
        return QueueItem(
            id=row["id"],
            lane=row["lane"],
            kind=row["kind"],
            priority=int(row["priority"]),
            mission_id=row["mission_id"],
            task_id=row["task_id"],
            status=row["status"],
            attempts=int(row["attempts"]),
            available_at=float(row["available_at"]),
            payload=_loads(row["payload"], {}),
            claimed_by=row["claimed_by"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def get_queue_item(self, item_id: str) -> QueueItem | None:
        with self._lock:
            row = self._execute(
                "SELECT * FROM queue_items WHERE id = ?", (item_id,)
            ).fetchone()
        return self._queue_row(row) if row else None

    def claim_next(self, lane: str, worker_id: str) -> QueueItem | None:
        """Atomically take the highest-priority ready job in one lane.

        Interpretation jobs for one conversation are serialized: a queued
        message never starts while an earlier message in the same conversation
        is still being interpreted, even when the lane has several workers.
        """
        now = _now()
        with self._lock:
            rows = self._execute(
                "SELECT * FROM queue_items WHERE lane = ? AND status = 'queued' "
                "AND available_at <= ? ORDER BY priority DESC, created_at ASC, "
                "rowid ASC",
                (lane, now),
            ).fetchall()
            if not rows:
                return None
            running = self._execute(
                "SELECT payload FROM queue_items WHERE status = 'running' "
                "AND kind = 'interpret_message'"
            ).fetchall()
            busy_conversations: set[str] = set()
            for item in running:
                payload = _loads(item["payload"], {})
                conversation_id = str(payload.get("conversation_id") or "")
                if conversation_id:
                    busy_conversations.add(conversation_id)
            row = None
            for candidate in rows:
                if candidate["kind"] == "interpret_message":
                    payload = _loads(candidate["payload"], {})
                    conversation_id = str(payload.get("conversation_id") or "")
                    if conversation_id and conversation_id in busy_conversations:
                        continue
                row = candidate
                break
            if row is None:
                return None
            cursor = self._execute(
                "UPDATE queue_items SET status='running', claimed_by=?, attempts="
                "attempts+1, updated_at=? WHERE id=? AND status='queued'",
                (worker_id, now, row["id"]),
            )
            if cursor.rowcount != 1:
                self._commit()
                return None
            self._commit()
            row = self._execute(
                "SELECT * FROM queue_items WHERE id = ?", (row["id"],)
            ).fetchone()
        return self._queue_row(row) if row else None

    def finish_queue_item(
        self,
        item_id: str,
        *,
        status: str = "done",
        available_at: float | None = None,
        error: str = "",
    ) -> QueueItem:
        with self._lock:
            item = self.get_queue_item(item_id)
            if item is None:
                raise NotFound(f"no queue item {item_id}")
            payload = dict(item.payload)
            if error:
                payload["last_error"] = str(error)[:2000]
            self._execute(
                "UPDATE queue_items SET status=?, available_at=?, payload=?, "
                "claimed_by='', updated_at=? WHERE id=?",
                (
                    str(status),
                    float(item.available_at if available_at is None else available_at),
                    _json(payload),
                    _now(),
                    item_id,
                ),
            )
            self._commit()
        return self.get_queue_item(item_id)  # type: ignore[return-value]

    def list_queue(
        self, *, lane: str | None = None, status: str | None = None, limit: int = 100
    ) -> list[QueueItem]:
        limit = max(1, min(int(limit), MAX_PAGE))
        clauses: list[str] = []
        params: list[Any] = []
        if lane:
            clauses.append("lane = ?")
            params.append(lane)
        if status:
            clauses.append("status = ?")
            params.append(status)
        sql = "SELECT * FROM queue_items"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY priority DESC, created_at ASC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._execute(sql, params).fetchall()
        return [self._queue_row(row) for row in rows]

    def recover_running_jobs(self) -> list[QueueItem]:
        """After a restart, no job is still running. Requeue each one."""
        with self._lock:
            rows = self._execute(
                "SELECT * FROM queue_items WHERE status = 'running'"
            ).fetchall()
            items = [self._queue_row(row) for row in rows]
            self._execute(
                "UPDATE queue_items SET status='queued', claimed_by='', updated_at=? "
                "WHERE status='running'",
                (_now(),),
            )
            self._commit()
        return items

    # -- provider state -------------------------------------------------
    def record_provider_state(
        self,
        provider: str,
        model: str,
        *,
        status: str,
        reason: str = "",
        retry_after: float = 0.0,
    ) -> None:
        with self._lock:
            self._execute(
                "INSERT OR REPLACE INTO provider_state (provider, model, status, "
                "reason, retry_after, checked_at) VALUES (?,?,?,?,?,?)",
                (provider, model, status, str(reason)[:2000], retry_after, _now()),
            )
            self._commit()

    def provider_states(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._execute("SELECT * FROM provider_state").fetchall()
        return [
            {
                "provider": row["provider"],
                "model": row["model"],
                "status": row["status"],
                "reason": row["reason"],
                "retry_after": float(row["retry_after"]),
                "checked_at": float(row["checked_at"]),
            }
            for row in rows
        ]

    # -- conversation preferences ---------------------------------------
    def set_preference(self, conversation_id: str, key: str, value: Any) -> None:
        with self._lock:
            self._execute(
                "INSERT OR REPLACE INTO preferences (conversation_id, key, value, "
                "updated_at) VALUES (?,?,?,?)",
                (conversation_id, str(key)[:64], _json(value), _now()),
            )
            self._commit()

    def get_preference(
        self, conversation_id: str, key: str, default: Any = None
    ) -> Any:
        with self._lock:
            row = self._execute(
                "SELECT value FROM preferences WHERE conversation_id = ? AND key = ?",
                (conversation_id, str(key)[:64]),
            ).fetchone()
        if row is None:
            return default
        return _loads(row["value"], default)

    def preferences(self, conversation_id: str) -> dict[str, Any]:
        with self._lock:
            rows = self._execute(
                "SELECT key, value FROM preferences WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchall()
        return {row["key"]: _loads(row["value"], None) for row in rows}

    # -- notifications --------------------------------------------------
    def _notification_row(self, row: sqlite3.Row) -> dict[str, Any]:
        run_id = row["mission_id"]
        work_item_id = ""
        for key in row.keys():
            if key == "work_item_id":
                work_item_id = row["work_item_id"]
                break
        if not work_item_id and run_id:
            run = self.get_mission(run_id)
            work_item_id = run.work_item_id if run is not None else ""
        return {
            "notification_id": row["notification_id"],
            "conversation_id": row["conversation_id"],
            "run_id": run_id,
            "mission_id": run_id,
            "work_item_id": work_item_id,
            "status": row["status"],
            "title": row["title"],
            "summary": row["summary"],
            "body": row["body"],
            "data": _loads(row["data"], {}),
            "read": bool(row["read"]),
            "read_at": float(row["read_at"]),
            "created_at": float(row["created_at"]),
        }

    def add_notification(
        self,
        notification_id: str,
        *,
        conversation_id: str = "",
        mission_id: str = "",
        work_item_id: str = "",
        status: str = "",
        title: str = "",
        summary: str = "",
        body: str = "",
        data: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Insert one notification once. A retry returns the stored row."""
        with self._lock:
            existing = self.get_notification(notification_id)
            if existing is not None:
                return existing
            if not work_item_id and mission_id:
                run = self.get_mission(mission_id)
                if run is not None:
                    work_item_id = run.work_item_id
            self._execute(
                "INSERT OR IGNORE INTO notifications (notification_id, "
                "conversation_id, mission_id, work_item_id, status, title, "
                "summary, body, data, read, read_at, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,0,0,?)",
                (
                    str(notification_id)[:200],
                    str(conversation_id)[:200],
                    str(mission_id)[:200],
                    str(work_item_id)[:200],
                    str(status)[:64],
                    str(title)[:300],
                    str(summary)[:2000],
                    str(body)[:1000],
                    _json(dict(data or {})),
                    _now(),
                ),
            )
            self._commit()
        return self.get_notification(notification_id)  # type: ignore[return-value]

    def get_notification(self, notification_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._execute(
                "SELECT * FROM notifications WHERE notification_id = ?",
                (notification_id,),
            ).fetchone()
        return self._notification_row(row) if row else None

    def list_notifications(
        self,
        *,
        conversation_id: str | None = None,
        mission_id: str | None = None,
        work_item_id: str | None = None,
        unread_only: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), MAX_PAGE))
        clauses: list[str] = []
        params: list[Any] = []
        if conversation_id:
            clauses.append("conversation_id = ?")
            params.append(conversation_id)
        if mission_id:
            clauses.append("mission_id = ?")
            params.append(mission_id)
        if work_item_id:
            clauses.append("work_item_id = ?")
            params.append(work_item_id)
        if unread_only:
            clauses.append("read = 0")
        sql = "SELECT * FROM notifications"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._execute(sql, params).fetchall()
        return [self._notification_row(row) for row in rows]

    def mark_notification_read(self, notification_id: str) -> dict[str, Any]:
        with self._lock:
            if self.get_notification(notification_id) is None:
                raise NotFound(f"no notification {notification_id}")
            self._execute(
                "UPDATE notifications SET read=1, read_at=? "
                "WHERE notification_id=? AND read=0",
                (_now(), notification_id),
            )
            self._commit()
        return self.get_notification(notification_id)  # type: ignore[return-value]

    def unread_notification_count(self, conversation_id: str = "") -> int:
        with self._lock:
            if conversation_id:
                row = self._execute(
                    "SELECT COUNT(*) AS n FROM notifications WHERE read = 0 "
                    "AND conversation_id = ?",
                    (conversation_id,),
                ).fetchone()
            else:
                row = self._execute(
                    "SELECT COUNT(*) AS n FROM notifications WHERE read = 0"
                ).fetchone()
        return int(row["n"])

    # -- idempotency ----------------------------------------------------
    def claim_operation(self, key: str, *, kind: str, subject_id: str) -> bool:
        """True the first time, False for a replay. Never raises on a replay."""
        with self._lock:
            try:
                self._execute(
                    "INSERT INTO operations (key, kind, subject_id, created_at) "
                    "VALUES (?,?,?,?)",
                    (key, kind, subject_id, _now()),
                )
            except sqlite3.IntegrityError:
                self._commit()
                return False
            self._commit()
            return True

    # -- diagnostics ----------------------------------------------------
    def counts(self) -> dict[str, int]:
        with self._lock:
            result: dict[str, int] = {}
            for name in (
                "conversations",
                "messages",
                "work_items",
                "tasks",
                "agent_runs",
                "sessions",
                "changes",
                "audit_events",
                "queue_items",
                "notifications",
            ):
                row = self._execute(f"SELECT COUNT(*) AS n FROM {name}").fetchone()
                result[name] = int(row["n"])
            result["missions"] = result.get("agent_runs", 0)
        return result


__all__ = ["OrchestratorStore", "SCHEMA_VERSION"]
