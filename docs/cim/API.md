# CIM API

## `ChangeProposal`

```python
ChangeProposal.from_mapping({
    "schema": "openultron.change.v1",     # optional, checked when present
    "change_id": "change-mission-1-1",
    "project_id": "proj-abc123",
    "mission_id": "mission-1",
    "task_id": "task-1",                  # optional
    "origin_agent_id": "implementer-mission-1",
    "workspace_id": "ws-mission-1",
    "base_revision": "<sha the patch was made against>",
    "changed_files": ["src/app.py"],
    "patch": "diff --git a/src/app.py ...",
    "summary": "Add the greeting route",
    "acceptance_criteria": ["GET /greeting returns 200"],
    "revision_attempt": 1,                # 0 for a first proposal
    "test_evidence": [],                  # list of {command, passed, summary}
    "metadata": {},
})
```

Validation rejects: unknown top-level fields, a patch over 5 MB, a patch
without `diff --git` hunks, absolute or traversing paths, NUL bytes and a
`changed_files` entry that is not in the patch.

## `ChangeRecord`

Returned by every call. Fields: `change_id`, `project_id`, `mission_id`,
`status` (`ChangeStatus`), `proposal`, `conflict` (`ConflictReport`),
`validation`, `reason`, `integration_revision`, `history`, `priority`,
`created_at`, `updated_at`.

## `ChangeIntegrationManager`

| Method | Purpose |
|---|---|
| `submit(proposal, priority=0)` | Validate and queue a change. Raises `DuplicateChange`, `InvalidProposal`, `RepositoryError`. |
| `get(change_id)` | Load one record. Raises `UnknownChange`. |
| `list(project_id=, status=, statuses=, limit=)` | Read records. |
| `process_queue(project_id, limit=10)` | Check, review and integrate queued work for one project. Returns the processed records. |
| `submit_revision(change_id, proposal)` | Replace the patch of a change that is in a revision state. |
| `request_revision(change_id, instructions=)` | Ask the dispatcher for a new patch. |
| `cancel(change_id)` | Cancel a queued change. |
| `recover()` | Requeue changes that were mid-flight. |
| `status(project_id)` | Counts by status, head, staging usage, last events. |
| `audit(change_id=None, limit=)` | Append-only event log. |

## Ports

```python
class RepositoryPort(Protocol):
    def head(self, project_id: str) -> str: ...
    def is_clean(self, project_id: str) -> bool: ...
    def has_revision(self, project_id: str, revision: str) -> bool: ...
    def create_staging(self, project_id: str, base_revision: str) -> str: ...
    def apply_patch(self, staging_path: str, patch: str) -> PatchOutcome: ...
    def commit(self, staging_path: str, message: str) -> str: ...
    def remove_staging(self, staging_path: str) -> None: ...
    def fast_forward(self, project_id: str, revision: str) -> bool: ...
    def diff(self, project_id: str, base_revision: str, revision: str) -> str: ...
    def revert(self, project_id: str, revision: str, message: str) -> str: ...
    def run_checks(self, staging_path: str, commands: list[str]) -> list[TestEvidence]: ...
```

`GitRepository.run_checks` refuses a staging tree that is missing, that moved
between commands, or that resolves inside the canonical project. Before and
after each command it compares a fingerprint of the canonical project (`HEAD`,
status, refs, worktree list, `.git/config`, `.git/hooks`); a change fails the
change with `a project check was stopped: ...`. The check itself is not
filesystem-confined; see [README.md](README.md#what-a-check-can-reach).

`PersistencePort` (`save`, `load`, `list`, `append_audit`, `read_audit`),
`CheckRunnerPort`, `ReviewPort` (`review(ReviewRequest) -> ReviewVerdict`),
`RevisionDispatcherPort` (`request_revision(RevisionRequest) -> bool`) and
`PolicyPort` (`allow(change_id, paths) -> bool`) have the same shape: a single
method, no framework types.

## Errors

All derive from `CIMError`: `InvalidProposal`, `InvalidTransition`,
`UnknownChange`, `DuplicateChange`, `RepositoryError`, `CheckError`.

## `ReviewVerdict`

```python
ReviewVerdict(
    verdict="pass" | "revise" | "escalate",
    findings=[{"issue": "...", "evidence": "path:line",
               "severity": "low|medium|high", "required_change": "..."}],
    summary="...",
    reviewer="model-or-human-id",
)
```

A `pass` that carries a `high` severity finding is invalid: the verdict must
agree with its own findings.

## `ConflictReport`

`paths` (conflicting files), `hunks` (the unmerged markers as text), `reason`
(`stale_base`, `patch_failed`, `head_moved`), `base_revision`,
`latest_revision`. It is attached to the record and to the revision request, so
the agent that made the change has everything it needs to produce a new patch.

## `SqliteChangeStore`

`SqliteChangeStore(path)` — WAL, schema version in `meta`, `changes`,
`audit`. `close()` releases the connection. The database is a normal SQLite
file; two processes must not write it at the same time, so in OpenUltron it
lives beside the orchestrator database under `~/.openjarvis/`.
