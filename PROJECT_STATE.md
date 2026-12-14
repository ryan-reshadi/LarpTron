# OpenUltron project state

Canonical checkpoint for the next agent. Update this file at every milestone.

**Last updated:** 2026-12-14
**Branch:** `main`
**Base commit:** `8c5c816` (setup-doc fixes)
**Working tree:** changed, not committed. New: broker package and workspace
integration, worker protocol, live protocol channel, local protocol worker,
broker routes, the failure ledger (`docs/FULL_SUITE_FAILURES.md`), tests and
docs. Modified: worker store, manager, provider contract, exports, app wiring,
Windows-host behavior in the scanner, Apple Calendar, throughput benchmark,
WhatsApp channel, Google Auth's empty-token guard, and host-portability test
fixtures.

## Current phase

- Stage D2 worker foundation: remediation present; local suites pass.
- Phase 2 (generic worker protocol): **implemented for version 1**, and
  reachable from the public task API through the production `local` provider.
  A real reasoning provider is still absent.
- Phase 4 (service broker): **implemented**. Workspace (offline read/write),
  Notion (read/write) and GitHub (read). No live Notion or GitHub credentials
  on this PC.
- Phase 9 (remote access): **not started**.
- Real Freebuff execution: **disabled**; no adapter exists in the tree.

## Implemented and verified by tests

| Area | Evidence |
|---|---|
| Task/event store with WAL, migrations, leases, message log | `tests/workers/test_worker_store.py`, `tests/workers/test_stage_d2_*.py` |
| Manager lifecycle, recovery, review, verification | `tests/workers/` (clean run passes) |
| Structured protocol v1 (7 message types, bounds, replay, correlation, rounds) | `tests/workers/test_protocol.py` |
| Broker policy (default deny, read/write split), strict parameters, rate limit, idempotency, timeout | `tests/broker/test_broker.py` |
| Approval binding to one exact payload, atomic one-use claim, expiry | `tests/broker/test_broker.py` |
| Scope enforcement (an enabled service grants only its read/write scopes) | `tests/broker/test_broker.py` |
| Workspace `list_notes`/`read_note` bounded to one notes directory | `tests/broker/test_workspace.py` |
| Workspace `write_note`: approval-required, atomic replace, SHA-256 read-back | `tests/broker/test_workspace.py` |
| Notion adapter with read-back verification | `tests/broker/test_broker.py` (mock transport) |
| GitHub read-only adapter | `tests/broker/test_broker.py` (mock transport) |
| Read-only broker HTTP surface, origin guarded | `tests/broker/test_broker_routes.py` |
| A task through `POST /v1/ultron/workers/tasks` receives a protocol channel; the production `local` provider issues one information and one action request, both validated, dispatched, audited and answered | `tests/server/test_worker_protocol_e2e.py` |
| The action asks for approval, surfaces as `waiting_for_approval`, is approved through `POST /v1/approvals/{id}/approve`, runs once, writes and verifies the note, and the task completes verified | `test_task_requests_information_and_an_approved_action` |
| A denied action leaves the task failed and writes nothing | `test_denied_action_stops_the_task_without_a_write` |
| A cancelled task denies its pending approval and shows no `waiting_for_approval` in status or list | `test_cancelled_action_writes_nothing` |
| Two concurrent public approval requests still execute exactly one write, and a later approval attempt returns 409 | `test_task_requests_information_and_an_approved_action` |
| Secret action parameters are redacted in the public message log | `test_public_message_log_redacts_secret_parameters` |
| Task status and task list show `waiting_for_approval` from pending broker approvals | `tests/workers/test_protocol.py` |
| Approval decisions are mirrored into task events (`approval_granted`/`approval_denied`) | `src/ultron/server/approval_routes.py`; E2E event assertions |
| The approval routes share the manager's store after the first worker request and use app state when injected | `src/ultron/server/approval_routes.py`, `worker_routes.py` |
| Approve/deny cannot override an executing or executed approval | `tests/broker/test_broker.py::test_claim_is_exclusive_and_deny_cannot_override_it` |
| Protocol log stores redacted parameters; rejected requests are audited | `tests/workers/test_protocol.py`, `tests/broker/test_broker.py` |
| A worker-claimed deadline is recorded, not trusted; broker and manager deadlines win | `parse_message`/`Envelope.to_dict` |
| ADP external-corpus provider reads both the normalised `content` schema and the current `conversations`/`messages` schemas | `tests/evals/datasets/test_adp_schema.py`; live ADP dataset test |
| Windows-host repairs: scanner filters to the host platform, Apple Calendar avoids POSIX-only `strftime` flags, throughput uses a monotonic timer, WhatsApp handles missing `npm`, and the loop-guard test uses the documented Python threshold | `tests/cli/test_scan.py`, `tests/connectors/test_apple_calendar.py`, `tests/bench/test_throughput.py`, `tests/channels/test_channel_contract.py`, `tests/agents/test_loop_guard.py` |

New this milestone: the live channel (`workers/channel.py`), the production
`local` provider (`workers/local.py`), the offline workspace integration
(`broker/workspace.py`), the public-API E2E test, and the ADP schema adapter
with its local regression test. The full-suite failure
triage is in `docs/FULL_SUITE_FAILURES.md` and summarised in "Full suite
status" below. Ruff is clean on the whole tree.

## Full suite status

The full tree was run on 2026-12-14 with
`pytest -q -rf --tb=line -p no:randomly`: **10,046 passed, 339 skipped, 76
failed**. Every remaining failure is listed by node ID, cause and baseline
result in `docs/FULL_SUITE_FAILURES.md`.

The pre-change baseline worktree at `8c5c816` produced **9,917 passed, 340
skipped, 126 failed**. The sorted 126 failure node IDs were identical between
baseline and the pre-fix tree, so this pass introduced none of them. This pass
then fixed 50 of the 126; the remaining 76 node IDs all exist in the baseline
set. Two live-skills tests now report the machine limit instead of the earlier
`No inference engine available` message because a fixture-only repair restores
production engine/agent registration after the test harness clears the
registries. Their IDs are unchanged.

| Remaining group | Count | Machine cause |
|---|---|---|
| Native memory/retrieval/CLI | 49 | `openjarvis_rust` is not installed and this PC has no `rustc` to build it. |
| POSIX permissions | 6 | Windows `chmod` ignores POSIX mode bits; `stat` reads `0o777` or `0o666` where the tests require `0o700` or `0o600`. |
| POSIX sandbox | 7 | The sandbox calls `os.setsid`/`os.killpg`, which do not exist on Windows. |
| Gemma.cpp live engine | 4 | No `gemma.cpp` model path is configured; no model file exists. |
| Skills live integration | 4 | `~/.openjarvis/skills` does not exist, and the running Ollama server has no `qwen3.5:4b` model (only `qwen2.5-coder:7b`). |
| Live connectors | 4 | Oura/Strava/Spotify/Google Tasks token files are absent from the isolated test home. |
| Windows symlink privilege | 2 | Creating the test fixture symlink needs `SeCreateSymbolicLinkPrivilege` or Developer Mode; this non-elevated account has neither. |

`google_auth.call_with_refresh` now raises `GoogleAuthError` when the stored
access token is empty instead of sending an invalid `Bearer ` header. The
Google Tasks live test is still credential-blocked, but it now names the missing
token file rather than an httpx protocol error.

So the "full pytest suite passes" criterion is still **not met on this Windows
PC**, but every remaining failure now has an exact failing assertion and a
per-failure machine proof in `docs/FULL_SUITE_FAILURES.md`; none is attributable
to product code. The worker, broker, approval and E2E suites are green. Test
changes are recorded in the ledger: the loop-guard test now asserts the
documented Python threshold (the Rust branch keeps the second-call assertion),
the model-convert hint assertion normalizes rich wrapping but still requires
both tokens, the worker-provider expectation includes the new `local` provider,
and the live-skills fixture restores engine/agent registration without changing
its assertions. No assertion coverage was dropped: the loop-guard second-call
check moved to the third call only for the Python backend, while the Rust
branch still checks the second call. No blanket skip was added. The former
"18 other" bucket is itemised in the ledger.

## Not implemented yet

- Freebuff ConPTY adapter; real reasoning-provider execution.
- Workflow manager, scheduler triggers wired to workflows, fast/workflow
  routing, `/fast`, `/workflow`, `/parallel`.
- Remote access (Tailscale or Cloudflare Tunnel), remote authentication,
  session revocation, HTTPS gateway.
- Verified mobile layout and PWA installation. `vite-plugin-pwa` and a manifest
  already exist in `frontend/`; neither was built or tested in this turn.
- Human task records and the Action Center UI.
- Calendar, Canvas and MCP adapter for the broker.
- Calling the broker from the chat brain. The public worker task API is now a
  production caller; chat is not.
- A reasoning provider. `local` follows a bounded plan in task metadata; it makes
  no model call and cannot decide what to do.
- A green full `pytest` run on this Windows PC. 76 environment-limited
  failures remain; `docs/FULL_SUITE_FAILURES.md` names and proves each one.
- Live Notion or GitHub calls. No token or database id is configured here.

## Known issues

- The `local` provider waits for approval inside `submit()`, so it holds one
  concurrency slot. With the default `ULTRON_WORKER_MAX_CONCURRENT=1`, other
  queued tasks wait while a person decides. A workflow manager should park the
  approval wait outside the execution slot.
- `local` trusts the task creator's plan in `metadata.protocol`. Policy, scopes,
  approval and verification still apply, but the plan is not model reasoning.
- Two existing timing tests have flaked on loaded runs of `tests/workers`:
  `test_timeout_does_not_reuse_a_slot_while_submit_runs` (closed-database
  thread warning) and `test_a_hanging_provider_cancel_is_bounded` (`close()`
  exceeded its 3 s bound). In this pass the latter failed once in a focused
  289-test run, then passed alone and on the 289-test rerun; the full suite
  passed it. This matches the known timer flake in the earlier plan. Investigate
  before accepting the Stage D gate; do not raise the bounds to hide a real
  stall.
- The existing `/v1/approvals/*` write routes do not apply the Origin/Host guard
  that the Ultron routes use. Fix before remote access is enabled.
- Approval state is still read or written by three modules (manager status,
  protocol, broker). The atomic `claim_action` transition makes concurrent use
  safe, but the state machine should move behind one service.
- `src/ultron/workers/protocol.py` owns parsing, persistence, dispatch and
  response formatting. It is about 1,100 lines; split it before adding message
  types.
- A broker call that times out cannot be stopped. It is recorded as `uncertain`
  and the idempotency key refuses an automatic retry.
- Verification is structural for worker results, read-back for Notion and
  workspace writes. It does not prove that a task's full intent was met.

## Next recommended action

1. Decide whether to build the Freebuff adapter behind the protocol, or the
   workflow manager first. The protocol and broker now have a working production
   caller and are ready for either.
2. Fix the approval-route CSRF guard before any remote exposure.
3. Add remote access only after authentication, revocation and HTTPS are in place,
   and test it from a different network.
