# OpenUltron project state

Canonical checkpoint for the next agent. Update this file at every milestone.

**Last updated:** 2026-12-14
**Branch:** `main`
**Mission:** `docs/OPENULTRON_MISSION.md` (authoritative specification)
**Working tree:** OpenUltron orchestrator, standalone CIM, tests, docs and
example configuration are present. Earlier worker/broker milestones are
committed and unchanged.

## Current phase

- OpenUltron orchestrator: **implemented** in `src/ultron/orchestrator/`.
  Supervisor, implementer and reviewer are separate model sessions; missions run
  end to end through isolated worktrees, CIM, review and acceptance.
- Change Integration Manager: **implemented** as the standalone package
  `src/change_integration_manager/` (no `ultron` import).
- OpenCode adapter over real HTTP: **proven against a scripted stub server**
  (`tests/orchestrator/stub_opencode.py`) that speaks `/global/health`,
  `POST /session`, `POST /session/{id}/message` and `POST /session/{id}/abort`.
  A real mission runs through the real adapter, scheduler, worktree, CIM, checks,
  review and acceptance, including a forced conflict with a revised patch.
- Live hosted model: **still not exercised on this PC.** No real `opencode
  serve` and no free hosted model are registered here; the stub replaces the
  model only. Without an eligible model a mission becomes
  `blocked_provider_unavailable` by design and does not fall back to local or
  paid inference.
- Earlier milestones (worker protocol, broker, approvals, live protocol channel)
  are unchanged; see `docs/OPENULTRON_DECISIONS.md` and git history.

## Implemented and verified by tests

| Area | Evidence |
|---|---|
| Deterministic core: proposal schema, state machines, versioned tasks, stale-version refusal | `tests/orchestrator/test_orchestrator_core.py` |
| Command router and command service (status, pause/resume, mute, cancel with confirmation, repeat) with no model call | same file, `TestRouter`/`TestCommandService`; `test_orchestrator_flows.py::TestDeterministicCommands` |
| Zero-spend policy: free hosted only, local refused, unknown cost refused, paid needs config **and** a stored authorization | `test_orchestrator_core.py::TestProvidersAndCost` |
| Workspace isolation: real `git worktree`, diff, dirty-workspace protection, project-root policy, command validation | `TestWorkspaces` |
| Conversation pipeline: remote interpretation, follow-up update of the same task, stale version refusal, newer message supersedes a pending one, replayed message id is not interpreted twice | `test_orchestrator_flows.py::TestTaskExtraction`, `TestConversationIndependence` |
| Mission pipeline: implement → integrate → review → accept, tasks closed, audit trail, canonical project updated | `TestMissionPipeline::test_a_mission_runs_end_to_end` |
| Approval gate for high-risk missions; reject and cancel leave the project untouched | `TestMissionPipeline` |
| Review revision: integrated change reverted, fresh revision from the latest head, second review passes, mission accepted | `test_a_review_revision_reverts_and_retries` |
| Real HTTP adapter path: stub OpenCode server drives a mission to `accepted`, canonical file present, tree clean, evidence and audit stored | `test_orchestrator_live_stub.py::TestHappyPath` |
| Real adapter through the natural-language `say` path (supervisor proposal → mission → accepted) | `test_a_message_drives_the_same_pipeline` |
| Forced mid-mission conflict over real HTTP: CIM conflict report → scheduler revision job → different patch on the new head → `accepted`; the identical patch is refused | `test_a_conflict_is_revised_until_it_integrates` |
| Adapter contract: per-role session, model ids sent, server error and missing reply reported, never invented | `TestAdapterContract` |
| No configured checks means the mission fails closed rather than claiming verification | `test_projects_without_checks_are_not_called_verified` |
| Concurrency: two missions in two workspaces, peak implementation parallelism observed ≥ 2 | `TestConcurrency` |
| Provider outage: message stays pending-ish, job requeued with backoff, no session created; mission blocked, not failed | `TestProviderOutage` |
| Recovery: running job requeued, lost session recorded, mid-run mission paused; pending interpretation requeued | `TestRecovery` |
| Speech: local transcription into the same pipeline, local TTS, mute, honest `unavailable` state, audio never sent to a model | `tests/orchestrator/test_orchestrator_speech_permissions.py` |
| Permission tiers per role, refusal raises, decisions audited | same file, `TestPermissions` |
| Durable checkpoints (`workspace_ready`, `change_submitted`, `integrated`, `accepted`) with metadata merges on fresh reads | same file, `TestCheckpoints` |
| HTTP surface and CLI | `tests/orchestrator/test_orchestrator_api.py` |
| CIM: validation, duplicate patch refusal, three-way apply, conflict dispatch, revision, checks, review verdicts, recovery, status | `tests/cim` (63 tests) |
| CIM is standalone | `tests/cim` imports no `ultron`; `pyproject.toml` lists both packages |

Last full run of the new suites: **193 passed** (`tests/orchestrator` 130 +
`tests/cim` 63), `ruff check` clean on the new packages.

## End-to-end state (scripted runtime, and scripted HTTP server)

A mission created from a message runs:

1. message routed to the interactive lane, supervisor returns a mission proposal;
2. implementation lane creates a worktree, runs the implementer, gets a change;
3. integration lane applies the patch to a staging tree at the latest head, runs
   the configured check, fast-forwards the project;
4. review lane reviews the integrated diff; acceptance recomputes evidence;
5. mission `accepted`, canonical project contains the file, tree clean, audit
   complete.

Two layers cover this path:

- the deterministic suite, with an in-process scripted runtime;
- the adapter suite (`test_orchestrator_live_stub.py`), where a local stub
  server answers the documented OpenCode HTTP routes and the real
  `OpenCodeRuntime` talks to it over TCP. Real missions reach `accepted`, and a
  forced conflict is revised and accepted on the second attempt.

A real `opencode serve` with a hosted free model has **not** been executed on
this machine. The adapter is no longer only tested against in-process fakes;
the remaining unverified part is the vendor server and its model.

## Invariants to keep

- No model edits the canonical checkout; the only way into the project is CIM.
- Acceptance is recomputed from the store and the change record; no agent can
  approve its own work.
- Paid inference is off unless authorized twice (configuration + stored row);
  local inference is always refused.
- An unknown state, unknown field, missing check or missing revision is an
  error, never a warning.
- `workers/`, `broker/` and their tests keep their public behaviour.

## Not done / limits

- A real `opencode serve` and a hosted free model are unverified here. The
  adapter itself is exercised over HTTP against the stub in the test suite.
- The speech surface accepts transcripts; microphone capture and TTS are not
  part of this milestone.
- No desktop panel; the HTTP API and `ultron mission` CLI are the interfaces.
- Windows service installation for the orchestrator is not implemented; run the
  API server as usual.

## How to run

```bash
export ULTRON_ORCHESTRATOR_RUNTIME=opencode      # needs an OpenCode server
export ULTRON_PROJECT_CHECKS='"python" -m pytest -q'
# ~/.openjarvis/orchestrator-models.json must list a free hosted model
ultron mission status
ultron mission create "Add a greeting file" --project /path/to/repo \
  --plan "Add greet.txt" --criteria "greet.txt exists"
ultron mission show <mission-id>
```

See `docs/architecture/openultron.md` and `docs/cim/README.md` for the full
configuration and API.
