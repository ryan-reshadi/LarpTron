# OpenUltron architectural decisions

Short records of choices that shape the system. Use the template in the master
specification for new entries.

---

## D-001 Worker protocol is a strict, versioned JSON contract

**Date:** 2026-12-14
**Status:** accepted

**Context:** Workers need to ask for information, request actions, report
progress and propose decompositions. Free-form text cannot be validated,
correlated or replayed safely.

**Chosen approach:** `src/ultron/workers/protocol.py` defines protocol version
`1` with seven message types, a fixed envelope, strict unknown-field rejection,
size/depth/count limits, request-id replay protection and response correlation.

**Why:** Policy, persistence and approval bind to structured fields. A malformed
or hostile message becomes a typed error, never a partial action.

**Rejected alternatives:** Text commands parsed by the manager (cannot be
bounded); one provider-specific schema (locks the core to Freebuff).

**Evidence:** `tests/workers/test_protocol.py`, including the hostile-mapping,
oversize-string, depth and correlation cases, and
`tests/server/test_worker_protocol_e2e.py`, which sends a task through the
public API.

**Revisit when:** a second provider needs a message type that cannot be expressed
as `progress_update` or `final_report`.

---

## D-002 Broker writes need approval bound to the exact payload

**Date:** 2026-12-14
**Status:** accepted

**Context:** A worker can change its mind between approval and execution. A
generic "approve the worker" flag would let an approval cover a different write.

**Chosen approach:** `sha256` of canonical `{service, operation, parameters}` is
stored in the pending approval. The broker recomputes it at execution, requires
status `approved`, checks expiry, task id and service/operation, then atomically
claims the row with `UPDATE ... WHERE status = 'approved'`. Exactly one consumer
can win that transition. After the call the row is `executed`. The approval is
one-use, including under concurrent callers. Parameters in the approval record
are redacted; the hash is the binding.

**Why:** Approval cannot drift from the action. A replay returns the stored
result through the idempotency key instead of executing again.

**Rejected alternatives:** Approve a worker session (too broad); approve a
free-text description (not verifiable).

**Evidence:** `test_approval_is_bound_to_the_exact_payload`,
`test_approved_write_runs_once_and_verifies`,
`test_approval_for_another_task_is_refused`,
`test_concurrent_approval_use_runs_once` (two threads, one execution),
`test_claim_is_exclusive_and_deny_cannot_override_it` (approve/deny guards),
and `test_task_requests_information_and_an_approved_action` (one public-API
task, one approved write, one successful audit row).

---

## D-003 Broker keeps its own SQLite file

**Date:** 2026-12-14
**Status:** accepted, revisit if the worker gateway moves to another database

**Context:** The specification prefers one database and no duplicate task
systems. Broker audit and idempotency rows are about external calls, not task
state.

**Chosen approach:** `broker.db` stores only `broker_audit` and
`broker_idempotency`. Task state, worker sessions, protocol messages and task
events stay in the worker store (`workers.db`). The protocol mirrors the
important broker results into worker events, so a task's history is complete in
one place.

**Why:** Separate ownership keeps the worker store migration surface small and
avoids two modules writing the same tables. No task state is duplicated.

**Rejected alternatives:** Add broker tables to `workers.db` (mixes concerns and
slows worker schema changes); no audit table (violates the audit requirement).

**Evidence:** `src/ultron/broker/store.py`, `test_read_result_and_audit`.

---

## D-004 Policy defaults to deny, with a read/write split

**Date:** 2026-12-14
**Status:** accepted

**Context:** A worker must never widen its own access, and enabling an
integration should not silently enable writes.

**Chosen approach:** `ULTRON_BROKER_SERVICES` names enabled services (default
empty). `ULTRON_BROKER_ALLOW_WRITES=1` is needed for any write. Operations
declare their access, scopes and approval requirement in code. An enabled
service grants `<service>.read`; the write switch also grants
`<service>.write`. An operation that asks for any other scope is refused.
Worker-supplied `required_permissions` and `approval` fields are recorded as
claims only.

**Why:** Two independent switches for two different risks. Default install
cannot write anywhere.

**Rejected alternatives:** Token presence enables a service (credential is not
consent); one global enable flag (no read/write separation).

**Evidence:** `test_default_deny_blocks_a_read`,
`test_write_needs_approval`, `test_operation_scope_must_be_granted`,
`test_policy_denial_is_a_structured_response`.

---

## D-005 Notion writes verify by reading the page back

**Date:** 2026-12-14
**Status:** accepted

**Context:** A 200 response from a create or update does not prove the page has
the requested content.

**Chosen approach:** After a write, the adapter reads the page, checks it is not
archived and compares the requested title and status. A mismatch is recorded as
`unverified`, the idempotency key is marked `unverified` and the approval is
consumed. The result is not reported as verified.

**Why:** Meets the "verify external outcomes" requirement. A failed read-back may
still have changed the page, so it is not retried blindly.

**Rejected alternatives:** Trust the write response (a claim); delete and retry
(unsafe side effect).

**Evidence:** `test_notion_create_task_verifies_by_reading_back`,
`test_notion_create_task_fails_when_readback_differs`.

---

## D-006 Freebuff stays disabled until its own acceptance gate passes

**Date:** 2026-12-14
**Status:** accepted

**Context:** The CLI is interactive and undocumented as an API. Prior audits
required proof of process identity, cancellation and recovery.

**Chosen approach:** The registry contains the deterministic `fake` worker and
the production `local` protocol worker. `local` follows a bounded plan from task
metadata through the real protocol and broker; it makes no model call and cannot
decide what to do. It is not Freebuff and does not satisfy the Freebuff
execution gate. No trust flag, no auto-update, no `--cwd` isolation claim.

**Why:** The protocol and broker need a production caller to be more than a
library. A plan-driven local provider closes that loop without pretending a
reasoning provider exists. The gate in the master specification is unchanged.

**Revisit when:** a ConPTY adapter passes its own lifecycle, cancellation and
restart tests, and an independent review accepts it.

---

## D-007 Remote access is not claimed before it is tested

**Date:** 2026-12-14
**Status:** open

**Context:** The product requires access from another network. Nothing in this
tree currently provides it. The local API is bound to loopback and trusted by
Host/Origin checks.

**Chosen approach:** Keep local access as the only supported mode until a private
access layer (Tailscale first) plus application authentication, session
revocation, HTTPS and a test from a different network are in place.

**Why:** An untested tunnel is either unreachable or exposed. Neither is useful.

**Next step:** see the roadmap in the master specification, Phase 9.

---

## D-008 The manager binds a per-task protocol channel to the provider

**Date:** 2026-12-14
**Status:** accepted

**Context:** The protocol, broker and task store existed, but only tests called
them. A provider had no supported way to ask for information or request an
action while it ran.

**Chosen approach:** `WorkerManager._execute` creates one
`workers.channel.ProtocolClient` for the task, calls the provider's
`bind_protocol(task_id, channel)` before `submit()`, and unbinds it in a
`finally` block. Every channel call builds a version-1 envelope and goes through
`ingest_worker_message`, so validation, persistence, policy, approval, audit and
response correlation are the same path as any other protocol message. The
provider sees only the channel, not the parser, broker or store.

The first production consumer is `LocalProtocolWorker`. It reads a bounded
`metadata.protocol.steps` plan, issues workspace requests, waits for approval,
resumes the exact request once and reports artifacts. The first offline broker
integration is `workspace`; its write is atomic, approval-gated and verified by
SHA-256 read-back.

**Why:** This is the honest seam. The provider is executing the task, so it
holds the channel; the manager still owns the slot, the task record and the
lifecycle. A future Freebuff adapter can use the same channel without a second
control path.

**Rejected alternatives:** Let the provider import the broker directly (bypasses
policy, audit and approval); keep protocol use in tests only (leaves the loop
unreachable); make chat the first caller (larger surface, weaker correlation).

**Evidence:** `tests/server/test_worker_protocol_e2e.py` enters through
`POST /v1/ultron/workers/tasks`, observes `waiting_for_approval`, approves
through the approval route, and asserts one executed write, one refused
unapproved attempt, task events and a verified result. The denial test asserts
no file and no `action_completed`. The cancellation test asserts that the task
list does not show `waiting_for_approval` and that its pending approval is gone.
A failure to approve within 120 seconds ends the local task, and the provider
stops on any terminal task state, so it cannot write after a timeout.

**Revisit when:** the workflow manager parks approvals outside an execution
slot, or a reasoning provider needs additional message types.
