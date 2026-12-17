# OpenUltron architectural decisions

Short records of choices that shape the system. Use the template in the master
specification for new entries.

> **Status note (2026-12-17):** This is a chronological decision log. Later code
> supersedes parts of earlier entries: paid inference has no authorization path
> (zero-cost-only enforcement), the embedded `/ui` page was removed in favor of
> the `/` Chat and `/ultron` HUD, and the current launcher adds local
> Magnitude/Nemotron interpretation plus local Whisper/Piper speech. For current
> behavior, use [`README.md`](../README.md) and
> [`docs/architecture/openultron.md`](architecture/openultron.md).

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
add one live contract run. *Done on 2026-12-15: see D-022.*

---

## D-015 A project must be inside the root, never above it

**Date:** 2026-12-14
**Status:** accepted

**Context:** The security review found that `validate_project_path` accepted a
path when either side contained the other. A caller could name `C:/Users/me`
while `ULTRON_PROJECT_ROOT` was `C:/Users/me/Documents`, and the whole profile
became a mission project.

**Chosen approach:** Only a resolved project path inside the resolved root is
allowed. The path is resolved with `strict=True` first, so `..`, a symlink and a
Windows case variant land on their real target before the comparison.

**Why:** Scope is a containment rule, not a hint. An ancestor of the root is
always a widening, never a legitimate choice.

**Rejected alternatives:** Comparing strings (misses symlinks and case);
allowing the root itself only (still needs the real path to compare).

**Evidence:** `test_orchestrator_security.py::TestProjectScope`, including the
regression test for an ancestor, traversal, a symlink and an uppercase Windows
path. A protected directory is refused by `WorkspaceManager.create`.

**Revisit when:** a second allowed root is needed; add a list, not an exception.

---

## D-016 An approval binds to the scope the user saw

**Date:** 2026-12-14
**Status:** accepted

**Context:** A high-risk mission waits in `awaiting_user_approval`. A later
`update_mission` proposal could change the goal, plan or criteria and keep the
approval, so the user approved one mission and another ran.

**Chosen approach:** `approve()` stores the SHA-256 of goal, plan, criteria,
project path, priority, risk and permissions in `metadata.approval`. Any later
scope change is refused (`PolicyViolation`) when an approval exists, and after
work has started. `update_mission` now also honours `expected_version`, so a
stale edit is refused instead of overwriting.

**Why:** Approval is evidence about a specific payload. A digest keeps that
binding without storing a second copy of the plan.

**Rejected alternatives:** Re-approval on every edit (silently drops the
decision); trusting the model to resend the same plan (a promise, not a check).

**Evidence:** `test_orchestrator_security.py::TestApprovalBinding` asserts the
change is refused, the plan is unchanged and the digest still matches the
mission. A rejected mission cannot be approved afterwards.

**Revisit when:** an approval needs to cover a re-planned mission; make that a
new approval with a new digest.

---

## D-017 Resume continues from the recorded stage

**Date:** 2026-12-14
**Status:** accepted

**Context:** Recovery paused mid-flight missions, but `/resume` queued a generic
`run_mission`. A mission paused after integration stopped there, and a mission
paused before integration re-ran the implementer.

**Chosen approach:** `MissionService.enqueue_run` reads the mission state and
the CIM record and queues the job for that stage: review, integration, revision
or implementation. The scheduler refuses to integrate a change twice and
matches a repeated patch by SHA-256 to the change that already carries it.
CIM refuses a base revision that does not exist in the project.

**Why:** A restart must not change the plan, duplicate work or accept work that
was reverted.

**Rejected alternatives:** Re-running the whole pipeline (duplicate commits and
sessions); resuming only by hand (leaves a stuck mission after a crash).

**Evidence:** `tests/orchestrator/test_orchestrator_recovery.py`: crash after
integration, crash before integration, an accepted mission retried with the
same patch, and two store instances claiming one queue row.

**Revisit when:** a stage needs a new side effect; record its checkpoint first.

---

## D-018 The implementer's shell is the remaining boundary gap

**Date:** 2026-12-14
**Status:** accepted, with a known residual risk

**Context:** OpenUltron confines the project path, refuses dangerous commands,
runs checks in a staging tree and lets only CIM write to the canonical project.
The implementer, however, runs in an OpenCode session where the model executes
its own tool calls with the user's account. A prompt that says "work only inside
the worktree" is text, not a sandbox.

**Chosen approach:** State the gap plainly and keep the surrounding controls
strong: a worktree per mission, a project-root containment check, a patch
contract that cannot escape the repository, CIM-only integration, and a review
of the integrated diff. Do not pretend the shell is contained. The operator must
set OpenCode's permission policy and, for untrusted projects, use a dedicated
account or machine.

**Why:** Claiming a sandbox that does not exist is worse than a documented gap.
An OS sandbox needs platform-specific work that this mission does not cover.

**Rejected alternatives:** A shell-command scraper for the model's tool calls
(bypassable); removing the implementer's tools (it could not implement).

**Evidence:** `TestCommandGuard` covers OpenUltron's own guard; the CIM tests
cover the patch boundary. No test claims the model's shell is contained.

**Revisit when:** a sandbox is available (container, Windows AppContainer or a
separate account); then add a test that an escape attempt is blocked.

---

## D-019 The local page is static, same-origin and unauthenticated

**Date:** 2026-12-14
**Status:** accepted

**Context:** The mission asks for a usable interface on desktop and phone
without an insecure public endpoint.

**Chosen approach:** `GET /ui` returns one static document with inline CSS and
JavaScript. It calls only the existing JSON API on the same origin, builds text
with escaping, loads no third-party resource, and is served with a restrictive
Content-Security-Policy, `nosniff` and `no-referrer`. It adds no endpoint and no
new authority. The document states that it has no login and must stay on
`127.0.0.1`.

**Why:** It makes the local control plane usable now without inventing an
authentication scheme or a tunnel that the mission forbids.

**Rejected alternatives:** A React build (a toolchain for one page); an
authenticated public endpoint (needs identity, TLS and hosting that cost money
or credentials).

**Evidence:** `test_orchestrator_api.py::test_the_local_ui_is_served` checks the
page and its security headers. The phone plan is in
`docs/architecture/remote-access.md`.

**Revisit when:** remote access is approved; add authentication before binding
to anything but loopback.

---

## D-020 A check gets a minimal environment, the staging tree and a bound

**Date:** 2026-12-14
**Status:** accepted

**Context:** A check is a command line the operator configured, but the code it
runs is project code, often just written by the implementer. It inherited the
whole server environment, so an API key or a model token in that environment was
readable from the check. `subprocess.run(timeout=...)` also killed only the
shell: a sleeping grandchild kept the pipe open, and a one-second timeout could
run for a minute.

**Chosen approach:** `change_integration_manager/check_env.py` builds the
environment from a platform allowlist (`PATH`, `SYSTEMROOT`, `TEMP`, `HOME` and
the like), every `ULTRON_*` name and an explicit passthrough list. A name that
contains `KEY`, `TOKEN`, `SECRET`, `PASSWORD` or `CREDENTIAL` as a whole segment
is never copied, even when listed; a check that needs a credential must read a
file. Checks already ran with `cwd=staging`; a test now proves that a plain
relative path reaches the staged copy. A computed deep relative path still
reaches the source checkout; D-021 records that limit. The check runs in its own
process group, and a timeout stops the whole tree with `taskkill /T` or
`killpg`, then reports `timed out after N s` in the change reason.

**Why:** The operator controls the command; the environment and lifetime are the
part the orchestrator can actually guarantee. Both are enforced at the one
place a check starts.

**Rejected alternatives:** Copying the environment and filtering secrets
(allowlist is smaller and auditable); trusting the check to behave (it runs
fresh project code); `subprocess.run(timeout=...)` alone (leaves children).

**Evidence:** `tests/cim/test_cim_check_isolation.py` proves a secret value in
the parent is absent from the check's environment and output, an allowlisted and
a passthrough name are visible, a secret-named passthrough is refused, the cwd
is the staging tree, a few `..` levels from it do not reach the source checkout
(a deep constructed relative path does; see D-021), and a sleeping check fails with a timeout reason while the canonical head, files and
tree stay unchanged and the staging directory is empty.

**Revisit when:** checks need a network policy or an OS sandbox; that is a larger
change than this record. The filesystem part was audited in D-021.

---

## D-021 Check filesystem confinement is not achieved; the canonical project is
fingerprinted

**Date:** 2026-12-15
**Status:** accepted, with a known unmet requirement

**Context:** D-020 gave a check a minimal environment, the staging tree as its
working directory and a bounded timeout. That is not confinement. A check still
runs as the server's account. An audit of the paths a check can take found three
ways out of the staging tree that no Python-level control can close: an absolute
path, a relative path with enough `..` levels, and a junction (Windows, no
privilege needed) or a symlink inside the tree. The staging worktree also shares
the project's object store, configuration and hooks, so a check can change the
canonical repository without ever naming its worktree.

**Chosen approach:** Stop implying that checks are confined. Enforce what the
process boundary can enforce, and detect the rest where it matters:

* refuse a staging root inside the project, and a staging tree that is missing,
  has moved between commands, resolves into the canonical project or contains
  it;
* check the staging path again at each write (`apply_patch`, every check,
  `commit`), so a link swapped in after creation cannot redirect a write into
  the checkout;
* fingerprint the canonical project before and after every check (`HEAD`,
  `git status`, refs, worktree list, `.git/config`, `.git/hooks`) and fail the
  change, without integrating, when any of them changed;
* in the failure reason, tell the operator to run `git -C <project> status` and
  undo the change, because the write is not undone automatically.

**Why:** Moving the working directory, filtering the environment and checking a
command string cannot stop code that builds an absolute path at runtime. A real
boundary needs a mechanism this mission excludes: a separate OS account, a
container, or an AppContainer or restricted-token launcher with an ACL grant on
the staging tree. An AppContainer profile would also need read access to the
interpreter, the virtual environment and TEMP, and the project would still sit
inside the same profile; that is a permission redesign, not a wrapper.

**What each mechanism can and cannot guarantee on this host:** the host runs
Windows with Python 3.11 in `.venv` inside the project, on an ordinary
non-elevated account, with Git for Windows and no container runtime. The escape
tests it must answer are `TestAbsolutePaths` (absolute read and write),
`TestRelativeTraversal` (computed deep relative read and write) and `TestLinks`
(junction read and write).

| Mechanism | What it would guarantee here | What it would not do, and what it needs |
|---|---|---|
| `cwd` | Only the starting directory | The escape tests already leave it: absolute, deep relative and junction access succeed. |
| Environment allowlist | No inherited credential value | No file permission changes; credential files stay readable, as the absolute read test shows. |
| Process group and tree kill (`CREATE_NEW_PROCESS_GROUP`, `taskkill /T`, `killpg`) | Lifetime only: it stops the check's process tree on timeout | It does not stop a write while the check runs, and a background child can outlive a passing check. It is not a filesystem control. |
| Python wrapper or command validation | A chosen directory and a refused command string | It runs with the same token, so absolute, relative and junction access still succeed; a runtime-built path bypasses a string check. |
| Job object (`CreateJobObject`) | Process lifetime and resource limits; `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` would close the background-write window | It applies no path check: the three escape tests would still succeed. A job object is not a filesystem control. |
| NTFS deny ACE | A real denial for a distinct SID | CIM uses the same token as the check, so denying that token denies CIM too. It needs an identity the check has and CIM does not. |
| Restricted token (`CreateRestrictedToken` with restricting SIDs) | Access is re-checked against a reduced SID list, so the user profile and the checkout (granted to the user SID) are denied and the three escapes fail | **Not launchable from this process:** it holds neither `SeAssignPrimaryTokenPrivilege` nor `SeImpersonatePrivilege` (checked with `whoami /priv`), so `CreateProcessAsUser` and `CreateProcessWithTokenW` fail. It also needs a native launcher, and read/execute grants on `.venv\Scripts\python.exe`, `.venv\Lib\site-packages`, the base interpreter, system DLLs and TEMP. This host's `.venv` sits **inside the project**, so that grant is a project subtree. `HOME` must be redirected or checks lose user configuration. |
| AppContainer profile (`CreateAppContainerProfile` + `STARTUPINFOEX`) | Kernel default-deny for the check and its descendants: the three escapes fail with an access error. The profile **can be created and deleted on this account without elevation** (verified here: HRESULT 0, a SID is returned) | It needs `PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES` in a `STARTUPINFOEX` launch path that `subprocess` does not offer, an ACL grant on the staging tree, and read/execute on `.venv\Scripts\python.exe`, `.venv\Lib\site-packages`, the base interpreter, system DLLs and TEMP; the `.venv` grant is again a project subtree. A partial implementation surfaces as a check error, not as a clean refusal. |
| Separate OS account | The cleanest kernel boundary: staging granted to the check account, the checkout to the user; the three escapes are denied, and credential files in the user profile are invisible | Administrative setup this mission excludes: create the account and its profile, grant read on the interpreter, `.venv` (a project subtree) and TEMP, and give up the user's `HOME` and configuration. |
| Container | A separate filesystem namespace: only a mounted staging tree is visible; the three escapes fail and a write elsewhere stays in the container layer | **Not available here:** no Docker or Windows container runtime is installed, and the mission excludes containers. It is also a large dependency. |

Only the AppContainer row and the separate-account row would turn the escape
tests from success into denial; the container would too, but it is not
installed; a restricted token would, but this process cannot launch one; a job
object and a process group would not.

**Rejected alternatives:** A command-string scraper for absolute paths
(bypassable, and the mission forbids a fake sandbox); copying the check into a
clone (the mission preserves the worktree model, and a clone is just as
reachable); auto-reverting a canonical change (would discard the operator's own
uncommitted work).

**Evidence:** `tests/cim/test_cim_check_filesystem.py` asserts that an absolute
read and write, a computed deep relative read and write, and a junction read and
write **succeed**, and that a change that writes the canonical worktree, config,
refs or a hook is detected and fails. The symlink test is skipped on this
Windows account (`WinError 1314`); the junction test covers the same property.
`tests/cim/test_cim_check_isolation.py` keeps the environment and
working-directory guarantees. `TestStagingIdentity` replaces a staging tree with
a junction to the project after the checks and asserts that `commit` and
`apply_patch` refuse it and that the canonical head, file and status stay
unchanged. One test writes through the swapped path first, which makes the
project dirty, and asserts that `commit` still refuses and does not move the
head. With the commit-time guard temporarily removed, both `commit` tests fail
(the late write is committed onto the branch); with the guard restored, all
three pass. Every out-of-tree write test also asserts that its staging tree is
gone and that one worktree remains. `remove_staging` on a link removes the link,
leaves the project untouched and prunes the stale worktree registration.

**Known behaviour change:** a check that runs `git branch`, `git worktree add`
or `git config` against its own worktree writes into the shared repository (refs,
the worktree registry or config) and now fails as `refs`, `worktrees` or
`config`. A check that needs throwaway repositories should create them with
`git init`.

**Late writes:** a check that leaves a background process can still write after
its fingerprint. The staging path is verified again before `apply_patch` and
`commit`, so a link swapped in after the last check is refused instead of
committing to the branch; a background process that commits on its own is caught
by the head comparison before the fast-forward.

**Revisit when:** an OS boundary is available. Then add a test that an escape
attempt is denied, and the fingerprint becomes a backstop instead of the
control.

---

## D-022 The live adapter uses OpenCode 2.5.1's v2 API, rotates free models and cold starts from one command

**Date:** 2026-12-15
**Status:** accepted

**Context:** OpenCode Desktop 2.5.1 on this PC serves the v2 HTTP API on a
loopback port with HTTP Basic auth (user `opencode`; password in
`~/.config/opencode/service.json`). The old adapter targeted older routes and a
fixed `127.0.0.1:4096` URL, which on this PC belongs to another program. The
free hosted models also enforce per-model usage limits.

**Chosen approach:**

- Routes: `GET /api/info`, `POST /api/session` (`title`, `agent`, `model`,
  `location.directory`), `POST /api/session/{id}/prompt` (`{text}`; the system
  prompt is prepended because v2 has no system field),
  `POST /api/experimental/session/{id}/wait`,
  `GET /api/session/{id}/message?order=asc&limit=200` with cursor pagination,
  `POST /api/session/{id}/interrupt` and `DELETE /api/session/{id}`. The
  implementer uses agent `build`; supervisor and reviewer use `plan`.
- Discovery: an empty `ULTRON_OPENCODE_URL` asks the OpenCode CLI
  (`service status`) for the running service. The CLI is looked up on PATH and
  in the bundled OpenCode Desktop locations when it is not on PATH. Password
  precedence: explicit value, `OPENCODE_PASSWORD`, `OPENCODE_SERVER_PASSWORD`,
  `~/.config/opencode/service.json`. `ULTRON_OPENCODE_START_SERVER=1` still
  starts a private `opencode serve` per workspace with a generated password.
- Free models: `~/.openjarvis/orchestrator-models.json` lists ten verified free
  OpenCode models, `cost_class: free`, `tools: true`. The reviewer runs through
  `SessionRunner` like the other roles: a failed turn marks the model
  unavailable and rotates across every eligible free model (not just two). The
  reviewer prompt now asks for the JSON verdict in one message without tools,
  because a tool-calling review needs a second model turn and free quotas are
  small per model. Each role attempt closes its runtime when it returns (its
  HTTP client, and any per-workspace server it started), and a cancelled turn
  is recorded as cancelled instead of rotating or marking the model unavailable.
  A provider error's `retryAfterMs` becomes the failed model's backoff window
  (clamped to 24 hours) instead of the 60-second default.
- Scratch artifacts: `__pycache__`, `.pytest_cache`, `.mypy_cache`,
  `.ruff_cache`, `node_modules`, `*.pyc`, `*.pyo`, `.coverage*`, `.DS_Store` and
  `Thumbs.db` are excluded from the workspace diff and from CIM's staging
  commit. Before this fix, a model running tests left a binary `.pyc` in the
  change (causing avoidable conflicts) and a check running pytest left `.pyc`
  files in the integrated commit.
- Cold start: `Start Ultron.cmd` runs `.venv\Scripts\pythonw.exe -m
  ultron.launcher --open`. The launcher loads `~/.openjarvis/orchestrator.env`
  as defaults, finds or starts the OpenCode service, starts or reuses the API
  with `runtime=opencode` (restarting an idle API with another runtime), starts
  or reuses the HUD, and opens `http://localhost:5173/ultron`. Only running jobs
  count as busy; queued jobs are durable and do not block a restart. If no
  shared service is reachable, the launcher passes
  `ULTRON_OPENCODE_START_SERVER=1` to the API for private per-workspace servers
  and logs that OpenCode will start per workspace. Logs:
  `~/.openjarvis/start.log`, `server.log`, `hud.log`.

**Why:** OpenCode Desktop updates independently and its CLI already knows the
live port and password, so discovery beats a fixed URL. Rotation and the
one-turn reviewer make limited free quotas usable without weakening the zero
spend policy. Keeping caches out of diffs and commits makes the integrated
change match what was proposed.

**Rejected alternatives:** pinning `127.0.0.1:4096` (not OpenCode here); a
single fixed model (one model's quota blocks review); editing OpenCode's global
agent config to add a no-tool reviewer (intrusive, and the prompt is enough);
committing everything in the staging tree (leaks check artifacts); treating a
failed turn as a pass (forbidden; the mission stays blocked instead).

**Evidence:** `tests/orchestrator/test_opencode_v2_runtime.py`,
`tests/orchestrator/test_orchestrator_live_stub.py`,
`tests/orchestrator/test_launcher.py`,
`test_orchestrator_core.py::TestModelRotation::test_a_failed_reviewer_rotates_to_the_next_free_model`,
`TestModelRotation::test_a_cancelled_turn_is_not_rotated_or_marked_unavailable`,
`TestWorkspaces::test_test_run_artifacts_are_not_part_of_a_change` and
`tests/cim/test_cim_file_shapes.py::TestFileShapes::test_check_artifacts_are_not_committed`.
Full cold start was verified on 2026-12-15 with the OpenCode Desktop app
closed, its background service stopped (`opencode-cli service status` reported
`stopped`), and the API and HUD stopped. `Start Ultron.cmd` was launched through
ShellExecute with `ULTRON_NO_BROWSER=1` (the browser-open step was skipped);
`start.log` showed the launcher starting the OpenCode background
service with the bundled CLI, `GET /api/info` returning 200 for OpenCode 2.5.1
at `http://127.0.0.1:28894`, the API up with `runtime=opencode` and ten free
models, the HUD up, and `Ultron startup complete`. Direct probes confirmed
OpenCode `/api/info` 200, API `/api/missions/status` 200, ten free provider
entries, HUD `/ultron` 200, and proxy `/v1/models` 200. The OpenCode Desktop
app stayed closed; its background service ran on its own.
Live mission `mission-2ecce07d8cde` (scratch Git repo, free model
`nemotron-3.5-super-vl-free`) reached `accepted` with one implementer session,
one integrated change and one reviewer session; acceptance checks were 6/6.
A first scratch mission exposed the cache conflict, the reviewer quota failure
and the reviewer tool-calling pattern; it was cancelled after the clean run and
both scratch repositories were removed.

**Revisit when:** OpenCode changes the v2 API or its free-model limits, or a
paid authorized provider is added. Keep the shared-service discovery path first
and the per-workspace server only as fallback.
