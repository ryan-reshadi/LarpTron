# Worker execution

OpenUltron owns the task state. A worker (a coding agent) only executes.
This page describes the lifecycle rules the worker manager enforces.

Only the built-in `fake` provider is registered in this stage. No real coding
agent is enabled, and no worker API can run a shell command.

## Task states

| State | Meaning |
|---|---|
| `pending` | Created, not assigned to a provider |
| `assigned` | Leased and queued, or inside a provider `submit()` call |
| `running` | The provider is working |
| `cancelling` | The user asked to stop it; the provider was notified |
| `completed` | The provider reported completion (not an acceptance) |
| `failed` | The provider failed, or the task timed out |
| `cancelled` | The user cancelled it |
| `interrupted` | The provider stopped before finishing |
| `reconciliation` | The manager could not prove the provider state |

Acceptance is tracked separately in `review_status` (`not_required`,
`review_required`, `approved`, `rejected`, `integrated`).

## Transitions

`pending -> assigned | cancelled | failed | reconciliation`

`assigned -> running | cancelling | cancelled | failed | interrupted | reconciliation`

`running -> cancelling | completed | failed | interrupted | reconciliation`

`cancelling -> cancelled | failed | interrupted | reconciliation`

`reconciliation -> completed | failed | cancelled | interrupted`

A terminal state never changes again. An illegal transition raises
`InvalidTransition` and leaves the row untouched.

A task in `reconciliation` can be cancelled through the normal cancel route or
resolved explicitly with `POST /v1/ultron/workers/tasks/{id}/resolve` and a
`status` plus a `reason`. The reason is written to the event history as
`reconciliation_resolved`. A repeated resolution with the same target is
idempotent; a different target is a conflict.

## Execution threads and concurrency slots

`max_concurrent` limits provider work, not just Python threads. A slot is held
until both conditions are true:

1. the task is terminal, and
2. the manager thread that called the provider has exited.

A timeout marks the task failed immediately but keeps its slot while the slow
`submit()` call is still on the stack. A cancel likewise cannot free a slot
early. This prevents a second task from starting while the first provider call
is still active.

## Terminal events

A terminal state writes exactly one terminal event: `completed`, `failed`,
`cancelled` or `interrupted` for provider and user transitions, and
`recovery_completed` or `reconciliation_resolved` for recovery and manual
resolution. The row change and that event commit in one database transaction,
so a crash cannot leave a terminal row without its event. A provider terminal
event goes through the same function that changes the row, so provider and
manager cannot both log it. A late completion
after a cancellation is stored on the `cancelled` event with
`completion_rejected: true`; it never turns the task into a success.

## Review and approval

`request_review()` is atomic for one task, including across manager instances
that share one SQLite database. Concurrent callers receive the same persisted
approval id; a unique partial index on live worker-result approvals enforces
the rule in the database. Separate database files are separate stores and are
not coordinated. A missing or expired approval reference is cleared, an
`approval_missing` or `approval_expired` event is written, and the next request
creates a new approval. An expired approval is never treated as approved.
Task listing looks approvals up in one batch query.

## Shutdown

`close()` is single-flight. The first caller owns shutdown; every other caller
waits for it (bounded by the shutdown budget) and returns the same report. A
non-owner never closes the store while the owner still needs it.

Shutdown sets the closing flag under the admission lock, cancels timers and
heartbeats, asks providers to cancel in one bounded thread, closes the
registry in another bounded thread (a provider `cancel()` or `close()` that
blocks cannot hang the caller), waits for any timeout callback and every
provider callback that already passed the closing check, joins every manager
thread it started, then caps event history and closes the store. A callback
that arrives after the flag is set returns without touching the database. A
callback or thread that outlives the budget is reported as an orphan
(`worker-callback`, `worker-timeout-callback`, `worker-provider-cancel`,
`worker-registry-close`) and keeps the store open, so no callback can write to
a closed database. If a callback holds the manager lock across a slow store
write, `close()` stops waiting for that lock at its own deadline and reports
`manager-lock`; it does not start a second shutdown. `wait_for_orphans()` joins
the work later, and a second `close()` finishes the deferred store shutdown.

`closed` in the close report means the shutdown call finished. It does not
mean the store closed. Check `store_closed` for the store. An orphan can leave
`closed=True` with `store_closed=False`, and that is intentional: the store
must stay open while manager work can still write to it.

The timeout bounds waits on the manager lock, provider `cancel()`/`close()`,
provider callbacks and manager threads. It does not bound the store's own
SQLite calls: another writer can hold the database for the store's busy
timeout. That wait is finite, but it can exceed the shutdown timeout.

Admission and shutdown share one lock. `create_task()`, `submit()` and
`create_and_submit()` check the closing flag under that lock, and
`create_and_submit()` holds it across both steps. Once shutdown begins, new
work is refused with `WorkerShuttingDown` (HTTP 503). An accepted and submitted
task is never stranded in `pending`. A task created but not submitted by the
closing manager becomes `failed` with a `manager_shutdown` event and an
explicit reason; it is not silently left for a later process.

Only tasks that are still active receive a `manager_shutdown` event, and the
event describes their real state. A provider can outlive the manager thread
that submitted it, so the active set is the slot set, not the thread map.
Queued tasks that never started become `interrupted`. A running task stays
`running` with a `manager_shutdown` event. When shutdown finishes with no
orphans it releases the old lease and writes `lease_released`, so the next
manager can reconcile the task immediately instead of waiting for the lease to
expire. If an orphan remains, the lease is kept: the old process may still be
alive. A later `close()` releases it once `wait_for_orphans()` shows that no
manager-owned work is left. After the store is closed, manager reads and user
operations raise `WorkerShuttingDown` (HTTP 503) instead of a raw SQLite
error; a direct store call still gets the database's closed-connection error.

## Retention

Task rows, results and leases are durable. Event history is capped only for
terminal tasks whose review is already settled:

- default maximum: 2000 events per task;
- the newest 200 events and the first event are kept;
- a `history_pruned` event records the removal.

Active tasks and tasks waiting for a review decision are never pruned. Results
are stored once at completion and are not deleted by retention.

## Project allowlist

A non-empty `project_path` must resolve to a directory on the registered
allowlist. Register roots with `ULTRON_WORKER_PROJECTS` (separated by `;` or
`,`), with the `worker_projects.json` file in the config directory, or with
`WorkerManager.register_project()`.

Paths are resolved and compared with Windows case-insensitive semantics. A path
must equal or be inside a registered root; a sibling with the same prefix is
rejected. Unregistered paths are refused with HTTP 403.

This is a delegation guard, not OS-level isolation. A registered project is
still only as safe as the worker that runs in it.

## Metadata limits

Metadata is validated on the Python object before it is serialized or copied,
so a hostile value cannot raise an uncontrolled error. The limits are:

- 64 KiB of JSON-encoded metadata (the encoded payload, with JSON's spaces);
- 16 levels of container nesting;
- 2000 values in total, containers included;
- 128 characters per key;
- 60 KiB per string value. An ASCII value at this limit fits inside the
  64 KiB payload; escaping (for example a quote character) counts toward the
  serialized cap and can still make the payload too large;
- JSON types only: objects with string keys, lists, strings, finite numbers,
  booleans and null. Cycles and other types are refused.

A hostile `Mapping` or sequence whose iteration raises is caught and reported
as a `WorkerError`. A violation raises `WorkerError` (HTTP 400). The same
validator runs for direct manager calls and for the HTTP routes.

## Execution identity and process ownership

A workspace is a place, not an owner. A process is never identified by a
workspace path, a command-line argument or a PID alone. The generic contract
is in `workers/ownership.py`:

- a local provider may return an `ExecutionIdentity` from
  `TaskWorker.execution_identity()`: PID, process creation time, a unique
  execution id and the workspace. All four are required; a missing workspace
  or execution id is an invalid identity, not a weaker match;
- the manager stores that identity with the task and, during recovery, checks
  it through the `ProcessInspector` boundary before trusting the provider;
- `alive=True` requires both process reads to match the recorded creation time;
  a missing or unreadable creation time is `None` (unknown), a creation-time
  mismatch is `False` (PID reuse), and a process that disappears during the
  check is `None`;
- a different workspace, a task with no workspace of its own, a conflicting
  lease or a missing identity is `None`;
- remote providers that track execution server-side return no local identity
  and prove state through `recover()` instead.

`PsutilInspector` is the only OS-specific part. Command lines are never read.
When ownership is not `True`, recovery keeps the task in `reconciliation`
rather than reporting success.

A provider with no process identity cannot prove that it ran on this machine.
It can still return structural evidence from `recover()`. That evidence proves
what the provider returned, not that the work happened. This is the documented
limit for identity-less providers; it is not independent process proof.

## Recovery evidence and result verification

A restart is not evidence, and a provider's summary is not evidence either.
`workers/verification.py` checks the retrieved result for structural evidence:

- a well-formed file change set (relative paths, valid change types);
- a unified diff with `---`/`+++` headers and at least one changed line;
- a non-empty test report whose tests all passed; or
- content-addressed artifacts (an id or path plus a SHA-256 digest) for
  non-code work.

A summary alone, an empty result, an error, a failing test or a malformed
artifact is not verified. The verdict is recorded on the result as
`verification` and exposed as `result_verified` in status.

Recovery resolves a task to `completed` only when the provider returns a result
with that structural evidence. A missing, empty or unreadable result leaves the
task in `reconciliation` with a reason. A provider that reports completion
while the task is `cancelling` is treated as contradictory and also goes to
`reconciliation`. Repeated recovery is idempotent: a task already in
`reconciliation` is not rewritten.

A live provider completion with a summary but no evidence still records
`completed` (the provider did report it), but `result_verified` is false and
`request_review()` refuses it. Review, approval and integration require a
verified result; a fabricated summary cannot queue an approval. The level here
is structural: OpenUltron proves a usable result was returned, not that the
task requirements were met. That remains a human review decision.

`FakeWorker` keeps no durable state, so after a restart it returns no status.
Its configured outcome is a test fixture, not proof that work happened.
