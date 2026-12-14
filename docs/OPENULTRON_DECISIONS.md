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

---

## D-009 OpenUltron is a new package, not a rewrite of the worker API

**Date:** 2026-12-14
**Status:** accepted

**Context:** The mission needs a local orchestrator with separate supervisor,
implementer and reviewer sessions, isolated workspaces and an integration
manager. The repository already has a worker protocol, a manager and a broker
that other code and tests depend on.

**Chosen approach:** `src/ultron/orchestrator/` is a modular monolith beside the
existing workers. It has its own store (`~/.openjarvis/orchestrator.db`), its own
queue, lanes and state machines. `workers.WorkerManager` keeps its API and its
tests; the orchestrator does not import it. Mission execution belongs to the
orchestrator's scheduler, because a mission is a multi-role lifecycle, not one
task.

**Why:** The worker API is a task/broker surface with its own protocol and
approvals. Bending it into a mission lifecycle would change contracts that
already have evidence, and would couple two concurrency models. A separate
package can be reasoned about, tested and removed without touching either.

**Rejected alternatives:** Put missions inside `WorkerManager` (breaks a tested
contract); a second repository (loses shared packaging and tests); a service
process per role (operational cost with no benefit on one machine).

**Evidence:** `tests/orchestrator/` (130 tests) runs the whole pipeline with a
real Git project and a deterministic runtime; `tests/workers/` is untouched and
still passes.

**Revisit when:** the worker manager and the orchestrator need to share one
queue.

---

## D-010 CIM is a standalone package with no ultron import

**Date:** 2026-12-14
**Status:** accepted

**Context:** Integration is the step most likely to be reused outside this
project, and the step where a hidden dependency would be most damaging: a bug in
review bookkeeping must not be able to touch model code.

**Chosen approach:** `src/change_integration_manager/` depends only on the
standard library and Git. It reaches OpenUltron through ports supplied by
`ultron/orchestrator/cim_adapter.py`: a dynamic repository, a reviewer adapter,
a revision dispatcher that queues a job, and a status mirror into the
orchestrator store. The package is declared in the wheel alongside `ultron`.

**Why:** The boundary is testable by import: `tests/cim` never imports `ultron`.
CIM can be lifted into another project with its tests and its documentation.

**Rejected alternatives:** Keep CIM inside `ultron` (convenient, untestable
boundary); call back into the orchestrator from CIM (inverts the dependency and
makes CIM unusable alone).

**Evidence:** `tests/cim` (63 tests), `docs/cim/`, and the `packages` entry in
`pyproject.toml`.

**Revisit when:** CIM needs to emit events to more than one consumer; add a port,
not an import.

---

## D-011 Changes travel as patches through a staged worktree

**Date:** 2026-12-14
**Status:** accepted

**Context:** Several missions can run at once, and a model can produce a
plausible-looking tree that does not apply to the current head.

**Chosen approach:** The implementer works in `git worktree add` at the mission's
base revision. The change is a `git diff` patch. CIM stages a fresh worktree at
the **latest** head, applies the patch with `git apply --3way`, runs checks,
re-reads the head, and only then `git merge --ff-only`. A failed apply produces a
conflict report that goes back to the originating agent, which must submit a
different patch based on the latest revision.

**Why:** The shared checkout is never edited by a model, a stale patch cannot
silently win, and a conflict has an owner. `--ff-only` makes "the head moved"
an explicit failure instead of a merge commit nobody reviewed.

**Rejected alternatives:** Branch merges (merge commits generated by a machine,
harder to audit); direct edits in the checkout (no isolation, no reviewable
artifact); rebase in the agent's worktree (moves the base without re-checking).

**Evidence:** `tests/cim/test_cim_integration.py` (apply, conflict, stale base,
revision), `tests/orchestrator/test_orchestrator_flows.py` (isolation, revision
after review revert, concurrency with two workspaces).

**Revisit when:** a project needs binary artifacts or generated files that a
text patch cannot carry.

---

## D-012 Zero spend fails closed, and configuration alone cannot spend

**Date:** 2026-12-14
**Status:** accepted

**Context:** The mission forbids paid inference by default and forbids local
model inference. A single environment variable is too easy to set by accident.

**Chosen approach:** `ZeroSpendPolicy` allows only hosted models with
`cost_class: "free"`. Local providers are refused even when free. Unknown cost is
refused. Paid inference requires `ULTRON_PAID_INFERENCE_AUTHORIZED=1`, a
provider allow-list, **and** a stored authorization row for that provider. With
no eligible model, reasoning raises `ProviderUnavailable` and the mission becomes
`blocked_provider_unavailable`; nothing falls back to a local model or to a
different provider.

**Why:** The failure mode is visible and cheap (a blocked mission), while the
alternative (a surprise bill) is neither.

**Rejected alternatives:** A `--free` flag per run (easy to flip); trusting the
registry alone (a wrong `cost_class` would spend money); a silent local fallback
(violates the mission and hides quality loss).

**Evidence:** `tests/orchestrator/test_orchestrator_core.py::TestProvidersAndCost`,
`test_orchestrator_flows.py::TestProviderOutage`, and the `zero_spend` block in
`GET /api/missions/status`.

**Revisit when:** a paid provider is authorized deliberately; the code path
already exists and is tested with a stored authorization.

---

## D-013 Deterministic commands answer before any model is involved

**Date:** 2026-12-14
**Status:** accepted

**Context:** "status", "pause", "mute" and "cancel ... confirm" must work when
the provider is down, and must not cost a token.

**Chosen approach:** The router matches a small command grammar (with and
without a leading slash) before the interpretation lane. A command is executed
by `CommandService` against the store, gets an assistant reply and an audit row,
and never creates a model session. Anything that is not an exact command goes to
the supervisor.

**Why:** Control must survive a provider outage. Command matching is cheap and
has no false positives on ordinary sentences, which keeps the model in charge of
language.

**Rejected alternatives:** Send everything to the model and let it emit a
command (fails when the model is unavailable); regex over all text (silently
swallows real requests).

**Evidence:** `test_orchestrator_flows.py::TestDeterministicCommands` asserts no
supervisor request is made; `TestRouter` asserts ordinary sentences are not
commands.

**Revisit when:** a command needs arguments that only a model can infer.

---

## D-014 The runtime adapter is proven against a scripted HTTP server

**Date:** 2026-12-14
**Status:** accepted

**Context:** An in-process fake runtime exercises the scheduler but says
nothing about the adapter's HTTP contract, session creation, model ids or error
reporting. The mission forbids claiming the reasoning path works because the
code exists.

**Chosen approach:** `tests/orchestrator/stub_opencode.py` is a threaded
`http.server` that answers the documented OpenCode routes. Tests give it one
scripted responder per role, then run real missions through the production
`OpenCodeRuntime`, scheduler, worktrees and CIM. The implementer responder edits
the real worktree, so the diff, checks, fast-forward and review are real.

**Why:** The only substituted part is the model's words. Everything between a
user message and an accepted mission is production code, reached over TCP.

**Rejected alternatives:** `httpx.MockTransport` (skips the server, headers and
session lifecycle); a monkeypatched runtime (proves nothing about the adapter);
waiting for vendor credentials (blocks verification the mission explicitly
requires).

**Evidence:** `tests/orchestrator/test_orchestrator_live_stub.py`: happy path to
`accepted` with a clean tree, the `say` path, a forced conflict revised into
acceptance with the identical patch refused, an HTTP 500 and a missing reply.
The stub binds an ephemeral port; the suite has run three times back to back
from a fresh clone of `origin/main` with the same result.

**Revisit when:** a real OpenCode server is available; keep the stub tests and
add one live contract run.
