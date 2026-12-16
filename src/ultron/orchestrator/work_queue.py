"""Read the user-visible work queue from a single SQLite snapshot."""

import sqlite3
from typing import Any, Mapping

GROUPS = ("in_progress", "queued", "waiting", "open")

# Standalone legacy tasks can also have a migrated work_items row. Either
# API can subsequently edit its copy, so use the newer record for that ID.
_QUEUE = """
WITH parents AS (
    SELECT w.work_item_id AS id, w.title, w.state, w.priority,
           w.created_at, w.updated_at, w.latest_run_id AS run_id
    FROM work_items w
    WHERE w.latest_run_id != '' OR NOT EXISTS (
        SELECT 1 FROM tasks t WHERE t.task_id = w.work_item_id
        AND t.mission_id = '' AND t.updated_at > w.updated_at
    )
    UNION ALL
    SELECT t.task_id, t.title, t.state, t.priority, t.created_at, t.updated_at, ''
    FROM tasks t WHERE t.mission_id = '' AND NOT EXISTS (
        SELECT 1 FROM work_items w WHERE w.work_item_id = t.task_id
        AND (w.latest_run_id != '' OR w.updated_at >= t.updated_at)
    )
), jobs AS (
    SELECT q.*, row_number() OVER (
        PARTITION BY mission_id, CASE WHEN mission_id = '' THEN task_id END
        ORDER BY (status = 'running') DESC, available_at, priority DESC, created_at, id
    ) AS preference
    FROM queue_items q WHERE status IN ('running', 'queued')
    AND (mission_id != '' OR task_id != '')
), activity AS (
    SELECT p.id, p.title, p.priority, p.created_at, p.run_id, p.state,
           r.state AS run_state, r.blocked_reason, j.kind, j.status AS job_status,
           j.available_at, max(p.updated_at, coalesce(r.updated_at, 0),
                               coalesce(j.updated_at, 0)) AS updated_at,
           CASE
             WHEN r.state IN ('cancelled', 'rejected') THEN 'open'
             WHEN r.state IN ('awaiting_user_approval', 'paused', 'needs_clarification',
                              'blocked_permission', 'blocked_resource',
                              'blocked_provider_unavailable', 'failed')
               OR (r.state IS NULL AND p.state = 'blocked') THEN 'waiting'
             WHEN j.status = 'running' THEN 'in_progress'
             WHEN j.status = 'queued' THEN 'queued'
             WHEN r.state IN ('created', 'ready', 'scheduled') THEN 'open'
             WHEN p.state = 'in_progress' OR r.state IS NOT NULL THEN 'in_progress'
             ELSE 'open'
           END AS status
    FROM parents p LEFT JOIN agent_runs r ON r.run_id = p.run_id
    LEFT JOIN jobs j ON j.preference = 1 AND j.mission_id = p.run_id
        AND (p.run_id != '' OR j.task_id = p.id)
    WHERE p.state NOT IN ('done', 'cancelled') AND coalesce(r.state, '') != 'accepted'
), ranked AS (
    SELECT *, count(*) OVER (PARTITION BY status) AS total,
           row_number() OVER (
               PARTITION BY status ORDER BY priority DESC, created_at, id
           ) AS position
    FROM activity
), paged AS (
    SELECT *, min((total - 1) / :limit, CASE status
        WHEN 'in_progress' THEN :in_progress WHEN 'queued' THEN :queued
        WHEN 'waiting' THEN :waiting ELSE :open END) AS page
    FROM ranked
)
SELECT * FROM paged WHERE position BETWEEN page * :limit + 1 AND (page + 1) * :limit
ORDER BY position
"""


def _stage(row: sqlite3.Row) -> str:
    state = row["run_state"] or row["state"]
    if row["status"] == "open" and state in {"cancelled", "rejected"}:
        return f"Last run {state}"
    if row["job_status"] and row["status"] in {"in_progress", "queued"}:
        kind = row["kind"]
        if kind == "run_mission":
            if state in {"planning", "created"}:
                return "Planning"
            if state in {"running", "ready", "scheduled"}:
                return "Implementation"
        else:
            return {
                "review_mission": "Review",
                "integrate": "Integration",
                "revise_change": "Revision",
            }.get(kind, kind.replace("_", " ").capitalize())
    return state.replace("_", " ").capitalize()


def read_work_queue(
    connection: sqlite3.Connection, limit: int, pages: Mapping[str, int]
) -> dict[str, Any]:
    groups = {name: {"total": 0, "page": 0, "rows": []} for name in GROUPS}
    params = {name: max(0, pages.get(name, 0)) for name in GROUPS}
    params["limit"] = limit
    for row in connection.execute(_QUEUE, params):
        group = groups[row["status"]]
        group["total"] = row["total"]
        group["page"] = row["page"]
        group["rows"].append(
            {
                "id": row["id"],
                "title": row["title"],
                "run_id": row["run_id"],
                "status": row["status"],
                "stage": _stage(row),
                "reason": (row["blocked_reason"] or "")
                if row["status"] == "waiting"
                else "",
                "available_at": row["available_at"]
                if row["job_status"] == "queued"
                and row["status"] in {"queued", "waiting"}
                else None,
                "updated_at": row["updated_at"],
            }
        )
    return {"groups": groups, "limit": limit}
