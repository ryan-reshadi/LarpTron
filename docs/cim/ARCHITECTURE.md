# CIM architecture

## Boundaries

```
change_integration_manager/
  contracts.py       proposal, record, status graph, conflict report, errors
  ports.py           RepositoryPort, PersistencePort, CheckRunnerPort,
                     ReviewPort, RevisionDispatcherPort, PolicyPort
  git_repository.py  the Git implementation of RepositoryPort
  store.py           the SQLite implementation of PersistencePort
  service.py         ChangeIntegrationManager: the state machine
```

The package depends on the standard library only. There is no import of
`ultron`, no runtime adapter, no HTTP client and no model SDK. A caller supplies
the ports; the defaults (`AllowAllPolicy`, `NullDispatcher`, `NoReview`) are
safe no-ops.

## Lifecycle

```
QUEUED ─▶ CHECKING ─▶ AUTO_MERGE_READY ─▶ TESTING ─▶ INTEGRATING ─▶ INTEGRATED
   │         │              │                │             │
   │         ├─▶ CONFLICTED │                │             └─▶ FAILED
   │         └─▶ REJECTED   │                ├─▶ REVIEW_PENDING ─▶ REJECTED
   │                        │                │                    └▶ CONFLICTED
   │                        ▼                ▼
   └─▶ CANCELLED     REVISION_REQUESTED ─▶ REVISION_IN_PROGRESS ─▶ REVALIDATING
                                                   │
                                                   └─▶ CONFLICTED / ESCALATED
```

Only the transitions in `contracts.ALLOWED_TRANSITIONS` are accepted;
`ensure_transition` raises `InvalidTransition` otherwise. Every transition is
recorded in `record.history` and in the audit table with a reason.

## Integration algorithm

1. **Validate** the proposal: schema, ids, patch size, changed paths (absolute,
   traversal and NUL bytes rejected), and that the base revision exists.
2. **Duplicate gate**: reject a patch whose SHA-256 equals an already integrated
   patch for the same project.
3. **Stage** with `git worktree add --detach <staging>/<change>` at the
   proposal's base revision. Staging lives outside the project.
4. **Check out the latest head** in a second worktree and `git apply --3way`
   the patch there. A failed three-way apply produces a `ConflictReport` with
   the affected paths and the unmerged hunks.
5. **Run the configured checks** in the staged tree. A non-zero exit marks the
   change `REJECTED` — unless `allow_unverified_checks` is on, which is
   deliberately explicit.
6. **Optional review**: with a `ReviewPort`, the diff goes to the reviewer.
   `revise` becomes a revision request; `escalate` becomes `ESCALATED`.
7. **Re-read the head**. If it moved since step 5, the change is retried from
   the new head (bounded by `max_integration_retries`); it never fast-forwards
   onto a head it did not check.
8. **Fast-forward** the project branch with `git merge --ff-only`. A non
   fast-forward is a conflict, not a forced update.
9. **Persist** the record with `integration_revision`, evidence and history, and
   remove the staging worktree.

The only lock is held around the short read-head/merge window. Checks, review
and model calls run outside it, so one slow check does not block other projects.

## Revisions

`request_revision` (or a conflict found by the service) emits a
`RevisionRequest` to the dispatcher with the conflict report, the base revision
and per-path instructions. `submit_revision` accepts a new patch for the same
`change_id` only when:

* the previous attempt exists and is in a revision state,
* the patch is not identical to the previous one,
* the base is the latest head at submission time.

An identical patch is refused (`DuplicateChange`), so a loop cannot spin.

## Persistence

SQLite with WAL, a `changes` table (record JSON keyed by `change_id`), an
`audit` table (append-only, one row per event) and a `meta` table with the schema
version. `recover()` marks changes that were mid-flight (`CHECKING`, `TESTING`,
`INTEGRATING`) as retryable so a restart does not strand them.

## Determinism and failure posture

* the control plane is deterministic: given the same proposal, base and checks,
  the outcome is the same;
* all decisions are persisted before the next step, so a crash leaves a
  recoverable record rather than a half-merged tree;
* anything unclear fails closed: unknown fields, unknown states, unknown
  revisions and missing checks are errors, not warnings.
